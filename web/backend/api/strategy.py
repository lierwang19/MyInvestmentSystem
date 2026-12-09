# -*- coding: utf-8 -*-
"""
Strategy API — 策略管理、结构化配置、试算预览与运行
====================================================
Endpoints:
  GET    /api/strategy/list                    获取所有策略
  POST   /api/strategy/clone                   克隆创建新策略
  PATCH  /api/strategy/{id}                    更新策略名称/描述/状态
  DELETE /api/strategy/{id}                    删除非内置策略
  GET    /api/strategy/{id}/config             获取策略配置（含 hash、备份状态与关联全局参数）
  PUT    /api/strategy/{id}/config             原子更新策略配置（支持结构化 JSON 或原始 YAML + 并发校验）
  POST   /api/strategy/{id}/rollback           从 .bak 回滚或重置为默认模板
  POST   /api/strategy/{id}/preview            Dry-run 试算参数修改对当前操作建议的影响（不写库）
  POST   /api/strategy/{id}/run                手动运行策略（支持指定账户或 all 全账户）
  GET    /api/strategy/{id}/signals            获取最近/指定运行信号
  GET    /api/strategy/{id}/decisions          获取最近/指定运行决策
  PATCH  /api/strategy/decisions/{decision_id} 更新决策执行状态（pending/executed/dismissed）
  GET    /api/strategy/{id}/runs               获取运行历史（含 meta 摘要）
"""
from __future__ import annotations

import copy
from web.backend import file_lock as fcntl
import hashlib
import json
import logging
import math
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

import yaml
from fastapi import APIRouter, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel

from web.backend.config import MARKET_DB_PATH, PROJECT_ROOT
from web.backend.database import get_db
from web.backend.response import StrictJSONRoute
from web.backend.time_utils import sh_timestamp_str
from web.backend.upload_security import ensure_within_root
from web.backend.utils import dict_factory

logger = logging.getLogger(__name__)
router = APIRouter(route_class=StrictJSONRoute)

PROTECTED_STRATEGY_IDS = {"dashu_v1"}

DEFAULT_DASHU_TEMPLATE: Dict[str, Any] = {
    "strategy": {
        "id": "dashu_v1",
        "name": "大数投资",
        "type": "value_accumulation",
        "description": "基于PB/PE低估值的组合投资策略。持有30+只股票,每行业资金≤3%,总仓位≤2/3。分批建仓,从一年低点计算减仓。",
    },
    "buy_rules": {
        "entry": {
            "max_pb": 2.0,
            "max_pe": 20.0,
            "market_pb_halt": 2.5,
        },
        "batch": {
            "high_pb_threshold": 1.5,
            "high_pb_drop_pct": 20,
            "low_pb_drop_pct": 10,
        },
        "position_limits": {
            "max_industry_pct": 3.0,
            "max_total_position_pct": 66.7,
            "min_portfolio_count": 30,
        },
    },
    "sell_rules": {
        "method": "from_1y_low",
        "from_1y_low": {
            "thresholds": [
                {"rise_pct": 100, "sell_ratio": 0.5},
                {"rise_pct": 200, "sell_ratio": 0.5},
                {"rise_pct": 400, "sell_ratio": 0.5},
            ],
        },
        "from_buy_pb": {
            "thresholds": [
                {"buy_pb_max": 1.0, "rise_pct": 100, "sell_ratio": 0.5},
                {"buy_pb_max": 1.5, "rise_pct": 75, "sell_ratio": 0.5},
                {"buy_pb_max": 2.0, "rise_pct": 50, "sell_ratio": 0.5},
            ],
        },
    },
    "other_rules": {
        "no_stop_loss": True,
        "no_chase_rise": True,
        "max_chase_rise_pct": 50,
        "reinvest_sell_proceeds": True,
    },
}


# ── Models ──

class StrategyConfigUpdate(BaseModel):
    config_yaml: Optional[str] = None
    config: Optional[Dict[str, Any]] = None
    expected_hash: Optional[str] = None


class StrategyCloneRequest(BaseModel):
    source_id: str = "dashu_v1"
    new_id: str
    name: str
    description: Optional[str] = None


class StrategyMetaUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None  # active | paused


class StrategyPreviewRequest(BaseModel):
    config: Dict[str, Any]
    account_id: Optional[str] = None


class DecisionStatusUpdate(BaseModel):
    status: str  # pending | executed | dismissed


class StrategyRollbackRequest(BaseModel):
    mode: str = "backup"  # backup | default
    expected_hash: Optional[str] = None


# ── Helpers ──

def _normalize_yaml_newlines(raw_text: str) -> str:
    return (raw_text or "").replace("\r\n", "\n").replace("\r", "\n")


def _config_sha256_from_bytes(raw_bytes: bytes) -> tuple[str, Optional[str]]:
    """计算原始字节的完整 SHA-256 及解码文本；合法 UTF-8 统一换行符后再哈希，非法 UTF-8 直接哈希原始字节并返回 None。"""
    try:
        text = raw_bytes.decode("utf-8")
        norm = _normalize_yaml_newlines(text)
        return hashlib.sha256(norm.encode("utf-8")).hexdigest(), text
    except UnicodeDecodeError:
        return hashlib.sha256(raw_bytes).hexdigest(), None


def _config_hash_from_bytes(raw_bytes: bytes) -> tuple[str, Optional[str]]:
    sha, text = _config_sha256_from_bytes(raw_bytes)
    return sha[:16], text


def _config_hash(raw_text: str) -> str:
    return hashlib.sha256(_normalize_yaml_newlines(raw_text).encode("utf-8")).hexdigest()[:16]


def _strategy_config_target(strategy: dict) -> str:
    """把 strategies.config_path 解析成绝对路径；空值或越出 config/ 一律 400。"""
    raw_path = (strategy.get("config_path") or "").strip()
    if not raw_path:
        raise HTTPException(status_code=400, detail="Strategy config_path is empty")
    candidate = os.path.join(PROJECT_ROOT, raw_path)
    return ensure_within_root(str(Path(PROJECT_ROOT) / "config"), candidate)


def _check_finite_num(val: Any, name: str, *, min_val: Optional[float] = None, max_val: Optional[float] = None, strict_gt: Optional[float] = None) -> float:
    if isinstance(val, bool) or type(val).__name__ == "bool_" or val is None:
        raise ValueError(f"{name} 必须为有效数值")
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} 必须为有效数值")
    if not math.isfinite(f):
        raise ValueError(f"{name} 必须为有限数值")
    if strict_gt is not None and f <= strict_gt:
        raise ValueError(f"{name} 必须大于 {strict_gt}")
    if min_val is not None and f < min_val:
        raise ValueError(f"{name} 不能小于 {min_val}")
    if max_val is not None and f > max_val:
        raise ValueError(f"{name} 不能大于 {max_val}")
    return f


def _optional_dict(parent: dict, key: str, section_name: str) -> dict:
    """读取可选映射配置段，None 视为空映射，非 dict 抛出 ValueError。"""
    val = parent.get(key)
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ValueError(f"{section_name} 必须为字典映射")
    return val


def _optional_list(parent: dict, key: str, section_name: str) -> list:
    """读取可选列表配置段，None 视为空列表，非 list 抛出 ValueError。"""
    val = parent.get(key)
    if val is None:
        return []
    if not isinstance(val, list):
        raise ValueError(f"{section_name} 必须为列表")
    return val


def _check_utf8_str(value: str, label: str) -> None:
    """要求字符串可严格 UTF-8 编码，拒绝 YAML \\uD800 等孤立代理项导致 FastAPI 响应 500。"""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{label}包含无法 UTF-8 编码的非法字符: {exc}") from exc


def _check_json_serializable_config(obj: Any, _seen: Optional[set[int]] = None) -> None:
    """递归校验策略配置不含非有限浮点（NaN/Infinity）、孤立代理字符、二进制字节、非法字典键及 YAML 循环引用。"""
    is_root = _seen is None
    if _seen is None:
        _seen = set()

    if obj is None or isinstance(obj, (int, bool)):
        return
    if isinstance(obj, str):
        _check_utf8_str(obj, "配置值")
        return
    if isinstance(obj, float) or type(obj).__name__ in ("float16", "float32", "float64", "float_"):
        if not math.isfinite(float(obj)):
            raise ValueError("配置包含非有限浮点数 (NaN/Infinity)")
        return
    if isinstance(obj, (bytes, bytearray, memoryview)):
        raise ValueError("配置包含二进制字节数据")

    if isinstance(obj, dict):
        obj_id = id(obj)
        if obj_id in _seen:
            raise ValueError("配置存在循环引用")
        _seen.add(obj_id)
        try:
            for k, v in obj.items():
                if k is not None and not isinstance(k, (str, int, float, bool)):
                    raise ValueError(f"不支持的配置键类型: {type(k).__name__}")
                if isinstance(k, str):
                    _check_utf8_str(k, "配置键")
                if isinstance(k, float) and not math.isfinite(k):
                    raise ValueError("配置键包含非有限浮点数 (NaN/Infinity)")
                _check_json_serializable_config(v, _seen)
        except RecursionError as exc:
            raise ValueError("配置嵌套层级过深或存在循环引用") from exc
        finally:
            _seen.discard(obj_id)
    elif isinstance(obj, (list, tuple)):
        obj_id = id(obj)
        if obj_id in _seen:
            raise ValueError("配置存在循环引用")
        _seen.add(obj_id)
        try:
            for item in obj:
                _check_json_serializable_config(item, _seen)
        except RecursionError as exc:
            raise ValueError("配置嵌套层级过深或存在循环引用") from exc
        finally:
            _seen.discard(obj_id)
    else:
        try:
            json.dumps(jsonable_encoder(obj), ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, OverflowError, UnicodeEncodeError, UnicodeDecodeError, RecursionError) as exc:
            raise ValueError(f"配置包含不可 JSON 序列化的值 ({type(obj).__name__}): {exc}") from exc

    if is_root:
        try:
            json.dumps(jsonable_encoder(obj), ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, OverflowError, UnicodeEncodeError, UnicodeDecodeError, RecursionError) as exc:
            raise ValueError(f"配置无法完成严格 UTF-8 JSON 编码: {exc}") from exc


def _to_safe_json_config_dict(raw_parsed: Any) -> tuple[Dict[str, Any], Optional[str]]:
    """把已解析 YAML 转为严格可 JSON 序列化的字典；失败时返回 ({}, 诊断原因) 绝不在 GET 时 500。"""
    if not isinstance(raw_parsed, dict):
        return {}, "配置文件顶层不是有效的 YAML 映射"
    try:
        _check_json_serializable_config(raw_parsed)
        encoded = jsonable_encoder(raw_parsed)
        if not isinstance(encoded, dict):
            return {}, "配置文件顶层编码后不是字典映射"
        json.dumps(encoded, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return encoded, None
    except (TypeError, ValueError, OverflowError, UnicodeEncodeError, UnicodeDecodeError, RecursionError) as e:
        return {}, f"配置文件包含非有限数值或不可序列化内容: {e}"


def validate_strategy_config(cfg: dict) -> None:
    """业务结构强校验，失败时抛出 ValueError。"""
    if not isinstance(cfg, dict):
        raise ValueError("策略配置顶层必须为字典映射")

    _check_json_serializable_config(cfg)

    if "strategy" in cfg and not isinstance(cfg["strategy"], dict):
        raise ValueError("strategy 配置段必须为字典映射")

    buy_rules = cfg.get("buy_rules")
    if not isinstance(buy_rules, dict):
        raise ValueError("缺少 buy_rules 配置段")

    entry = _optional_dict(buy_rules, "entry", "buy_rules.entry")
    batch = _optional_dict(buy_rules, "batch", "buy_rules.batch")
    limits = _optional_dict(buy_rules, "position_limits", "buy_rules.position_limits")

    max_pb = _check_finite_num(entry.get("max_pb"), "入场 PB 上限 (max_pb)", strict_gt=0, max_val=20)
    _check_finite_num(entry.get("max_pe"), "入场 PE 上限 (max_pe)", strict_gt=0, max_val=200)
    _check_finite_num(entry.get("market_pb_halt"), "市场 PB 暂停线 (market_pb_halt)", strict_gt=0, max_val=20)
    if entry.get("min_score") is not None:
        _check_finite_num(entry.get("min_score"), "最低评分门槛 (min_score)", min_val=0, max_val=100)

    high_pb = _check_finite_num(batch.get("high_pb_threshold"), "偏高入场 PB 阈值", strict_gt=0, max_val=20)
    if high_pb > max_pb:
        raise ValueError(f"偏高入场 PB 阈值 ({high_pb}) 不能大于入场 PB 上限 ({max_pb})")
    _check_finite_num(batch.get("high_pb_drop_pct"), "偏高加仓跌幅 (%)", strict_gt=0, max_val=95)
    _check_finite_num(batch.get("low_pb_drop_pct"), "偏低加仓跌幅 (%)", strict_gt=0, max_val=95)

    max_ind = _check_finite_num(limits.get("max_industry_pct"), "单行业仓位上限 (%)", strict_gt=0, max_val=100)
    max_total = _check_finite_num(limits.get("max_total_position_pct"), "总仓位上限 (%)", strict_gt=0, max_val=100)
    if max_ind > max_total:
        raise ValueError(f"单行业仓位上限 ({max_ind}%) 不能大于总仓位上限 ({max_total}%)")
    if limits.get("min_portfolio_count") is not None:
        _check_finite_num(limits.get("min_portfolio_count"), "最低持股数", min_val=1, max_val=300)

    sell_rules = cfg.get("sell_rules")
    if not isinstance(sell_rules, dict):
        raise ValueError("缺少 sell_rules 配置段")

    method = sell_rules.get("method", "from_1y_low")
    if method not in ("from_1y_low", "from_buy_pb"):
        raise ValueError("sell_rules.method 必须为 from_1y_low 或 from_buy_pb")

    low_cfg = _optional_dict(sell_rules, "from_1y_low", "sell_rules.from_1y_low")
    low_ths = _optional_list(low_cfg, "thresholds", "sell_rules.from_1y_low.thresholds")
    if method == "from_1y_low" and not low_ths:
        raise ValueError("from_1y_low 卖出模式至少需要一条阈值")
    prev_rise = -1.0
    for idx, t in enumerate(low_ths):
        if not isinstance(t, dict):
            raise ValueError(f"from_1y_low 第 {idx + 1} 档格式无效")
        r = _check_finite_num(t.get("rise_pct"), f"from_1y_low 第 {idx + 1} 档涨幅", strict_gt=0, max_val=5000)
        _check_finite_num(t.get("sell_ratio"), f"from_1y_low 第 {idx + 1} 档卖出比例", strict_gt=0, max_val=1.0)
        if r <= prev_rise:
            raise ValueError("from_1y_low 卖出档位涨幅必须严格递增")
        prev_rise = r

    pb_cfg = _optional_dict(sell_rules, "from_buy_pb", "sell_rules.from_buy_pb")
    pb_ths = _optional_list(pb_cfg, "thresholds", "sell_rules.from_buy_pb.thresholds")
    if method == "from_buy_pb" and not pb_ths:
        raise ValueError("from_buy_pb 卖出模式至少需要一条阈值")
    seen_buckets = set()
    for idx, t in enumerate(pb_ths):
        if not isinstance(t, dict):
            raise ValueError(f"from_buy_pb 第 {idx + 1} 档格式无效")
        b = _check_finite_num(t.get("buy_pb_max"), f"from_buy_pb 第 {idx + 1} 档买入PB上限", strict_gt=0, max_val=20)
        _check_finite_num(t.get("rise_pct"), f"from_buy_pb 第 {idx + 1} 档涨幅", strict_gt=0, max_val=5000)
        _check_finite_num(t.get("sell_ratio"), f"from_buy_pb 第 {idx + 1} 档卖出比例", strict_gt=0, max_val=1.0)
        if b in seen_buckets:
            raise ValueError(f"from_buy_pb 存在重复的买入 PB 上限档位 ({b})")
        seen_buckets.add(b)

    other_rules = _optional_dict(cfg, "other_rules", "other_rules")
    if other_rules.get("max_chase_rise_pct") is not None:
        _check_finite_num(other_rules.get("max_chase_rise_pct"), "不追涨涨幅上限 (%)", strict_gt=0, max_val=500)


def _dump_strategy_yaml(cfg: dict) -> str:
    return yaml.dump(cfg, allow_unicode=True, default_flow_style=False, sort_keys=False)


def _atomic_write_text(target_path: str, content: str) -> None:
    cfg_dir = os.path.dirname(target_path) or "."
    tmp_fd, tmp_path = tempfile.mkstemp(dir=cfg_dir, suffix=".tmp")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8", newline="\n") as wf:
            wf.write(_normalize_yaml_newlines(content))
            wf.flush()
            os.fsync(wf.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _file_exists_strict(path: str) -> bool:
    """仅将 FileNotFoundError 视为文件不存在，其余 OSError（如 EIO/EACCES）向上抛出。"""
    try:
        os.stat(path)
        return True
    except FileNotFoundError:
        return False


def _recover_pending_publish_unlocked(target_path: str) -> bool:
    """在已持有目标文件锁的前提下，先严查 .bak 与 .bak.pending 元数据，再核对日志与现版哈希：

    - 若现版 SHA-256 == expected_live_sha256：说明上次先替换现版已提交而 .bak 未发布，原子补写 prev_content 到 .bak；
    - 否则（崩溃在替换现版之前，或已成功回滚）：绝不覆盖已有 .bak，仅清理过期的 .bak.pending。
    """
    _file_exists_strict(target_path + ".bak")
    pending_bak_path = target_path + ".bak.pending"
    try:
        os.stat(pending_bak_path)
    except FileNotFoundError:
        return False
    try:
        with open(pending_bak_path, "r", encoding="utf-8") as pf:
            raw_pending = pf.read()
    except FileNotFoundError:
        return False
    except UnicodeDecodeError:
        raw_pending = None
    except OSError:
        # 瞬时读取故障：绝不删除仍有效的 .bak.pending，向上抛错告知调用方恢复尚未完成
        raise

    rec = None
    if raw_pending is not None:
        try:
            rec = json.loads(raw_pending)
        except (ValueError, TypeError):
            rec = None
    prev_content = rec.get("prev_content") if isinstance(rec, dict) else None
    exp_sha = rec.get("expected_live_sha256") if isinstance(rec, dict) else None
    if not isinstance(prev_content, str) or not isinstance(exp_sha, str) or not exp_sha:
        try:
            os.unlink(pending_bak_path)
        except FileNotFoundError:
            pass
        return False

    live_sha = ""
    raw_live = None
    try:
        with open(target_path, "rb") as lf:
            raw_live = lf.read()
    except FileNotFoundError:
        raw_live = None
    if raw_live is not None:
        live_sha, _ = _config_sha256_from_bytes(raw_live)

    prev_sha = hashlib.sha256(_normalize_yaml_newlines(prev_content).encode("utf-8")).hexdigest()
    recovered = False
    if live_sha == exp_sha and prev_sha != exp_sha:
        _atomic_write_text(target_path + ".bak", prev_content)
        recovered = True
    try:
        os.unlink(pending_bak_path)
    except FileNotFoundError:
        pass
    return recovered


def _recover_pending_publish(target_path: str) -> bool:
    """若上次双文件发布在现版替换与 .bak 替换之间中断或双故障，加锁后按预写日志安全恢复 .bak；绝不用 exists() 吞掉 I/O 故障。"""
    pending_bak_path = target_path + ".bak.pending"
    try:
        os.stat(pending_bak_path)
    except FileNotFoundError:
        return False
    cfg_dir = os.path.dirname(target_path) or "."
    lock_path = os.path.join(cfg_dir, f".{os.path.basename(target_path)}.lock")
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            return _recover_pending_publish_unlocked(target_path)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _atomic_replace_with_backup(
    target_path: str,
    new_content: str,
    existing_content: Optional[str],
) -> None:
    """可恢复的双文件预写日志发布：先持久化 .bak.pending JSON 日志，再依次替换现版与 .bak。

    - 若崩溃在现版替换之前：现版与原 .bak 均未变动，下次校验 live 哈希不匹配并清理 .bak.pending；
    - 若现版替换失败：原现版与原 .bak 均未变动，清理全部临时文件；
    - 若 .bak 替换失败：立即用回滚临时文件原子恢复原现版；
      - 若回滚成功：清理 .bak.pending，恢复 (原现版, 原 .bak)；
      - 若回滚亦失败（或两步之间进程中断）：保留持久化 .bak.pending 供下次读写按哈希恢复 prev_content 到 .bak。
    """
    _recover_pending_publish_unlocked(target_path)
    pending_bak_path = target_path + ".bak.pending"

    cfg_dir = os.path.dirname(target_path) or "."
    norm_new = _normalize_yaml_newlines(new_content)
    norm_old = _normalize_yaml_newlines(existing_content) if existing_content is not None else None
    if norm_old is not None and norm_new == norm_old:
        if existing_content != norm_new:
            _atomic_write_text(target_path, norm_new)
        return
    tmp_live_fd, tmp_live_path = tempfile.mkstemp(dir=cfg_dir, suffix=".live.tmp")
    tmp_bak_path: Optional[str] = None
    has_pending_journal = False
    keep_pending_for_recovery = False
    tmp_restore_path: Optional[str] = None
    live_replaced = False
    try:
        with os.fdopen(tmp_live_fd, "w", encoding="utf-8", newline="\n") as wf:
            wf.write(norm_new)
            wf.flush()
            os.fsync(wf.fileno())
        if norm_old is not None:
            journal_payload = json.dumps(
                {
                    "prev_content": norm_old,
                    "expected_live_sha256": hashlib.sha256(norm_new.encode("utf-8")).hexdigest(),
                },
                ensure_ascii=False,
            )
            tmp_pend_fd, tmp_pend_path = tempfile.mkstemp(dir=cfg_dir, suffix=".pending.tmp")
            try:
                with os.fdopen(tmp_pend_fd, "w", encoding="utf-8", newline="\n") as pf:
                    pf.write(journal_payload)
                    pf.flush()
                    os.fsync(pf.fileno())
                os.replace(tmp_pend_path, pending_bak_path)
                has_pending_journal = True
            except Exception:
                try:
                    os.unlink(tmp_pend_path)
                except OSError:
                    pass
                raise

            tmp_bak_fd, tmp_bak_path = tempfile.mkstemp(dir=cfg_dir, suffix=".bak.tmp")
            with os.fdopen(tmp_bak_fd, "w", encoding="utf-8", newline="\n") as bf:
                bf.write(norm_old)
                bf.flush()
                os.fsync(bf.fileno())

            tmp_res_fd, tmp_restore_path = tempfile.mkstemp(dir=cfg_dir, suffix=".restore.tmp")
            with os.fdopen(tmp_res_fd, "w", encoding="utf-8", newline="\n") as rf:
                rf.write(norm_old)
                rf.flush()
                os.fsync(rf.fileno())

        os.replace(tmp_live_path, target_path)
        live_replaced = True
        if tmp_bak_path is not None:
            try:
                os.replace(tmp_bak_path, target_path + ".bak")
                tmp_bak_path = None
            except Exception:
                rollback_ok = False
                if tmp_restore_path is not None:
                    try:
                        os.replace(tmp_restore_path, target_path)
                        tmp_restore_path = None
                        rollback_ok = True
                    except OSError:
                        rollback_ok = False
                if not rollback_ok:
                    keep_pending_for_recovery = True
                raise
    finally:
        if not live_replaced:
            try:
                os.unlink(tmp_live_path)
            except OSError:
                pass
        if has_pending_journal and not keep_pending_for_recovery:
            try:
                os.unlink(pending_bak_path)
            except OSError:
                pass
        for leftover in (tmp_bak_path, tmp_restore_path):
            if leftover is not None:
                try:
                    os.unlink(leftover)
                except OSError:
                    pass


def _atomic_backup_file(src_path: str, bak_path: str) -> None:
    """使用同目录临时文件 + os.replace 原子发布 .bak，避免并发读到半写入备份。"""
    with open(src_path, "r", encoding="utf-8") as rf:
        raw = rf.read()
    _atomic_write_text(bak_path, raw)


def _parse_strategy_yaml_strict(yaml_text: str) -> tuple[bool, Any]:
    """解析策略 YAML，严格区分空文档与显式 YAML 值（如 null/[]/false/0/""/{}）。

    Returns:
        (has_document, parsed_value):
        - (False, None): 文件为空或仅含空白/注释（无 YAML 文档节点）
        - (True, parsed_value): 包含显式 YAML 文档节点，保留原始解析值不做 or {} 归并
    """
    loader = yaml.SafeLoader(yaml_text)
    try:
        node = loader.get_single_node()
        if node is None:
            return False, None
        return True, loader.construct_document(node)
    except (yaml.YAMLError, ValueError, OverflowError, TypeError, AttributeError, KeyError, IndexError, RecursionError) as exc:
        if isinstance(exc, yaml.YAMLError):
            raise
        raise yaml.YAMLError(f"YAML 值构造失败: {exc}") from exc
    finally:
        loader.dispose()


def _locked_strategy_yaml_read(
    config_path: str,
    *,
    raise_on_yaml_error: bool = False,
    raise_on_decode_error: bool = False,
) -> tuple[str, Any, bool, str, bool, Optional[str]]:
    """在同一策略文件锁内依次严查 .bak、恢复挂起日志并读取现版 YAML，确保配置、哈希与备份状态原子一致。"""
    cfg_dir = os.path.dirname(config_path) or "."
    os.makedirs(cfg_dir, exist_ok=True)
    lock_path = os.path.join(cfg_dir, f".{os.path.basename(config_path)}.lock")
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            has_backup_before = _file_exists_strict(config_path + ".bak")
            recovered_backup = _recover_pending_publish_unlocked(config_path)
            config_yaml_text = ""
            raw_parsed: Any = None
            has_yaml_doc = False
            config_hash = ""
            read_error: Optional[str] = None
            raw_bytes: Optional[bytes] = None
            try:
                with open(config_path, "rb") as f:
                    raw_bytes = f.read()
            except FileNotFoundError:
                raw_bytes = None
            if raw_bytes is not None:
                config_hash, decoded_text = _config_hash_from_bytes(raw_bytes)
                if decoded_text is None:
                    if raise_on_decode_error:
                        raise UnicodeDecodeError(
                            "utf-8",
                            raw_bytes,
                            0,
                            len(raw_bytes),
                            "invalid UTF-8 bytes in strategy config",
                        )
                    read_error = "配置文件包含无效 UTF-8 字节，无法解码"
                else:
                    config_yaml_text = decoded_text
                    try:
                        has_yaml_doc, raw_parsed = _parse_strategy_yaml_strict(config_yaml_text)
                    except yaml.YAMLError as e:
                        if raise_on_yaml_error:
                            raise
                        has_yaml_doc = False
                        raw_parsed = None
                        read_error = f"配置文件 YAML 语法无效: {e}"
            return (
                config_yaml_text,
                raw_parsed,
                has_yaml_doc,
                config_hash,
                has_backup_before or recovered_backup,
                read_error,
            )
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _locked_strategy_yaml_update(
    config_path: str,
    build_fn,
    *,
    expected_hash: Optional[str] = None,
    allow_create: bool = False,
    post_write_fn=None,
) -> tuple[str, dict, str, bool]:
    """在单一文件锁保护下执行：恢复挂起日志 → 严格检查现版(仅将 FileNotFoundError 视为缺失) → 强制版本校验 → 写前确认备份状态 → 崩溃安全原子替换与备份。"""
    cfg_dir = os.path.dirname(config_path)
    os.makedirs(cfg_dir, exist_ok=True)
    lock_path = os.path.join(cfg_dir, f".{os.path.basename(config_path)}.lock")

    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            if allow_create and _file_exists_strict(config_path):
                raise HTTPException(status_code=409, detail="目标策略配置文件已存在，禁止直接覆盖")
            existing_bytes: Optional[bytes] = None
            try:
                with open(config_path, "rb") as rf:
                    existing_bytes = rf.read()
            except FileNotFoundError:
                existing_bytes = None

            existing_raw: Optional[str] = None
            if existing_bytes is not None:
                if allow_create:
                    raise HTTPException(status_code=409, detail="目标策略配置文件已存在，禁止直接覆盖")
                cur_hash, existing_raw = _config_hash_from_bytes(existing_bytes)
                clean_expected = (expected_hash or "").strip()
                if not clean_expected:
                    raise HTTPException(
                        status_code=409,
                        detail="缺少策略配置版本校验码 (expected_hash)，请刷新页面获取最新版本后再保存或回滚",
                    )
                if clean_expected != cur_hash:
                    raise HTTPException(
                        status_code=409,
                        detail="策略配置文件已被其他页面或操作修改，请刷新后再保存或回滚",
                    )
            elif not allow_create and (expected_hash or "").strip():
                raise HTTPException(
                    status_code=409,
                    detail="目标策略配置文件不存在或状态已变更，请刷新后再保存或回滚",
                )

            had_backup_before = False if allow_create else _file_exists_strict(config_path + ".bak")
            recovered_backup = _recover_pending_publish_unlocked(config_path)
            parsed_cfg, new_text = build_fn(existing_raw if existing_raw is not None else "", config_path)
            norm_new_text = _normalize_yaml_newlines(new_text)

            try:
                _atomic_replace_with_backup(
                    config_path,
                    norm_new_text,
                    existing_raw,
                )
            except OSError:
                raise
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"写入策略配置失败: {e}")

            wrote_backup = bool(
                existing_raw is not None and norm_new_text != _normalize_yaml_newlines(existing_raw)
            )
            has_backup = had_backup_before or recovered_backup or wrote_backup

            if post_write_fn is not None:
                try:
                    post_write_fn(config_path)
                except Exception:
                    if allow_create:
                        try:
                            os.unlink(config_path)
                        except OSError:
                            pass
                    raise

            return _config_hash(norm_new_text), parsed_cfg, norm_new_text, has_backup
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _locked_write_yaml(
    config_path: str,
    new_text: str,
    expected_hash: Optional[str] = None,
    *,
    allow_create: bool = False,
) -> str:
    """兼容包装器：走统一单锁原子写入链路。"""
    def _build(_existing_raw: str, _path: str):
        return {}, new_text

    new_hash, _, _, _ = _locked_strategy_yaml_update(
        config_path,
        _build,
        expected_hash=expected_hash,
        allow_create=allow_create,
    )
    return new_hash


def _load_linked_global_params() -> Dict[str, Any]:
    """读取全站共享策略参数摘要（供策略配置页展示上下游关联关系，只读）。"""
    out: Dict[str, Any] = {
        "pb_bottom": 1.0,
        "pb_average": 2.5,
        "max_position_pct": 95.0,
        "min_total_score": 70,
        "pb_anchor_count": 0,
        "pe_anchor_count": 0,
        "market_pb": None,
        "market_pb_date": None,
    }
    try:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT key, value FROM system_settings WHERE key IN ('pb_bottom', 'pb_average', 'max_position')"
            ).fetchall()
            kv = {r[0]: r[1] for r in rows}
            if kv.get("pb_bottom"):
                out["pb_bottom"] = float(kv["pb_bottom"])
            if kv.get("pb_average"):
                out["pb_average"] = float(kv["pb_average"])
            if kv.get("max_position"):
                out["max_position_pct"] = round(float(kv["max_position"]) * 100, 1)
    except Exception:
        pass

    try:
        scoring_path = os.path.join(PROJECT_ROOT, "config", "scoring.yaml")
        try:
            with open(scoring_path, "r", encoding="utf-8") as f:
                scfg = yaml.safe_load(f) or {}
        except FileNotFoundError:
            scfg = None
        if isinstance(scfg, dict):
            out["min_total_score"] = (scfg.get("outputs") or {}).get("min_total_score", 70)
            pos = scfg.get("positives") or {}
            out["pb_anchor_count"] = len((pos.get("pb") or {}).get("anchors_by_industry") or {})
            out["pe_anchor_count"] = len((pos.get("pe_ttm") or {}).get("anchors_by_industry") or {})
    except Exception:
        pass

    try:
        import engine as strategy_engine
        mpb, _, mdate = strategy_engine._fetch_market_pb(MARKET_DB_PATH)
        out["market_pb"] = mpb
        out["market_pb_date"] = mdate
    except Exception:
        pass

    return out


# ── GET /api/strategy/list ──

@router.get("/strategy/list")
def list_strategies():
    """获取所有策略列表"""
    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        c.execute("SELECT * FROM strategies ORDER BY created_at")
        rows = c.fetchall()
        return {"status": "success", "data": rows}


# ── POST /api/strategy/clone ──

@router.post("/strategy/clone")
def clone_strategy(body: StrategyCloneRequest):
    """基于现有策略克隆创建一个新策略及独立 YAML 文件。"""
    new_id = body.new_id.strip()
    if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{1,39}$", new_id):
        raise HTTPException(
            status_code=400,
            detail="策略 ID 须为 2~40 位字母、数字、下划线或连字符，且以字母或数字开头",
        )
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="策略名称不能为空")

    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        c.execute("SELECT * FROM strategies WHERE id = ?", (new_id,))
        if c.fetchone():
            raise HTTPException(status_code=409, detail=f"策略 ID '{new_id}' 已存在")

        c.execute("SELECT * FROM strategies WHERE id = ?", (body.source_id,))
        src = c.fetchone()
        if not src:
            raise HTTPException(status_code=404, detail=f"源策略 '{body.source_id}' 不存在")

        src_path = _strategy_config_target(src)
        try:
            _src_yaml_text, src_cfg, src_has_yaml_doc, _, _, _ = _locked_strategy_yaml_read(
                src_path,
                raise_on_yaml_error=True,
                raise_on_decode_error=True,
            )
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="源策略配置文件编码无效（非合法 UTF-8）")
        except yaml.YAMLError as e:
            raise HTTPException(status_code=400, detail=f"源策略配置文件 YAML 语法无效: {e}")

        if not src_has_yaml_doc:
            cfg = copy.deepcopy(DEFAULT_DASHU_TEMPLATE)
        else:
            if not isinstance(src_cfg, dict):
                raise HTTPException(status_code=400, detail="源策略配置文件格式无效")
            try:
                _check_json_serializable_config(src_cfg)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=f"源策略配置校验失败: {e}")
            cfg = copy.deepcopy(src_cfg)

        if "strategy" in cfg and not isinstance(cfg["strategy"], dict):
            raise HTTPException(status_code=400, detail="源策略配置文件中 strategy 字段格式无效")
        cfg.setdefault("strategy", {})
        cfg["strategy"]["id"] = new_id
        cfg["strategy"]["name"] = name
        if body.description is not None:
            cfg["strategy"]["description"] = body.description
        try:
            validate_strategy_config(cfg)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"策略配置校验失败: {e}")

        rel_path = f"config/strategies/{new_id}.yaml"
        target_path = ensure_within_root(
            str(Path(PROJECT_ROOT) / "config"),
            os.path.join(PROJECT_ROOT, rel_path),
        )
        yaml_text = _dump_strategy_yaml(cfg)

        def _build_clone(_existing_raw: str, _path: str):
            return cfg, yaml_text

        def _insert_strategy_row(_path: str) -> None:
            now_ts = sh_timestamp_str()
            try:
                c.execute("""
                    INSERT INTO strategies
                    (id, name, description, strategy_type, selector_type, allocator_type, status, config_path, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
                """, (
                    new_id,
                    name,
                    body.description if body.description is not None else (src.get("description") or ""),
                    src.get("strategy_type") or "value_accumulation",
                    src.get("selector_type") or "scoring",
                    src.get("allocator_type") or "dashu_positioning",
                    rel_path,
                    now_ts,
                    now_ts,
                ))
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        _locked_strategy_yaml_update(
            target_path,
            _build_clone,
            allow_create=True,
            post_write_fn=_insert_strategy_row,
        )
        c.execute("SELECT * FROM strategies WHERE id = ?", (new_id,))
        created = c.fetchone()
        return {"status": "success", "message": f"策略「{name}」已创建", "data": created}


# ── PATCH /api/strategy/decisions/{decision_id} ──
# 放在 /strategy/{strategy_id} 之前，避免路由冲突

@router.patch("/strategy/decisions/{decision_id}")
def update_decision_status(decision_id: int, body: DecisionStatusUpdate):
    """更新单条操作建议的执行状态（pending / executed / dismissed）。"""
    if body.status not in ("pending", "executed", "dismissed"):
        raise HTTPException(status_code=400, detail="status 必须为 pending、executed 或 dismissed")

    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT id FROM strategy_decisions WHERE id = ?", (decision_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail="决策记录不存在")
        now_ts = sh_timestamp_str()
        c.execute(
            "UPDATE strategy_decisions SET status = ?, updated_at = ? WHERE id = ?",
            (body.status, now_ts, decision_id),
        )
        conn.commit()
    return {"status": "success", "data": {"id": decision_id, "status": body.status, "updated_at": now_ts}}


# ── PATCH /api/strategy/{strategy_id} ──

@router.patch("/strategy/{strategy_id}")
def update_strategy_meta(strategy_id: str, body: StrategyMetaUpdate):
    """更新策略名称、描述或启停状态。"""
    if body.status is not None and body.status not in ("active", "paused"):
        raise HTTPException(status_code=400, detail="status 必须为 active 或 paused")

    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        c.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,))
        strategy = c.fetchone()
        if not strategy:
            raise HTTPException(status_code=404, detail=f"Strategy '{strategy_id}' not found")

        new_name = body.name.strip() if body.name is not None else strategy["name"]
        if not new_name:
            raise HTTPException(status_code=400, detail="策略名称不能为空")
        new_desc = body.description if body.description is not None else strategy.get("description", "")
        new_status = body.status if body.status is not None else strategy.get("status", "active")
        now_ts = sh_timestamp_str()

        c.execute(
            "UPDATE strategies SET name = ?, description = ?, status = ?, updated_at = ? WHERE id = ?",
            (new_name, new_desc, new_status, now_ts, strategy_id),
        )
        conn.commit()
        c.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,))
        return {"status": "success", "data": c.fetchone()}


# ── DELETE /api/strategy/{strategy_id} ──

@router.delete("/strategy/{strategy_id}")
def delete_strategy(strategy_id: str):
    """删除自定义克隆策略（内置默认策略 dashu_v1 受保护不可删）。"""
    if strategy_id in PROTECTED_STRATEGY_IDS:
        raise HTTPException(status_code=400, detail=f"内置策略 '{strategy_id}' 不可删除")

    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        c.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,))
        strategy = c.fetchone()
        if not strategy:
            raise HTTPException(status_code=404, detail=f"Strategy '{strategy_id}' not found")

        config_path = _strategy_config_target(strategy)
        c.execute("DELETE FROM strategy_signals WHERE strategy_id = ?", (strategy_id,))
        c.execute("DELETE FROM strategy_decisions WHERE strategy_id = ?", (strategy_id,))
        c.execute("DELETE FROM strategy_runs WHERE strategy_id = ?", (strategy_id,))
        c.execute("DELETE FROM strategies WHERE id = ?", (strategy_id,))
        conn.commit()

    for p in (config_path, config_path + ".bak"):
        try:
            os.remove(p)
        except OSError:
            pass

    return {"status": "success", "message": f"策略 '{strategy_id}' 已删除"}


# ── GET /api/strategy/{strategy_id}/config ──

@router.get("/strategy/{strategy_id}/config")
def get_strategy_config(strategy_id: str):
    """获取策略配置详情（含 YAML、哈希、备份状态及关联全局参数）"""
    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        c.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,))
        strategy = c.fetchone()
        if not strategy:
            raise HTTPException(status_code=404, detail=f"Strategy '{strategy_id}' not found")

        config_path = _strategy_config_target(strategy)
        config_yaml_text, raw_parsed, has_yaml_doc, config_hash, has_backup, read_error = _locked_strategy_yaml_read(
            config_path
        )
        if read_error is not None:
            config_content: Dict[str, Any] = {}
            config_error: Optional[str] = read_error
        elif not has_yaml_doc:
            config_content = {}
            config_error = None
        else:
            config_content, config_error = _to_safe_json_config_dict(raw_parsed)

        return {
            "status": "success",
            "data": {
                "strategy": strategy,
                "config": config_content,
                "config_yaml": config_yaml_text,
                "config_hash": config_hash,
                "has_backup": has_backup,
                "config_readable": config_error is None,
                "config_error": config_error,
                "linked_global_params": _load_linked_global_params(),
            },
        }


# ── PUT /api/strategy/{strategy_id}/config ──

@router.put("/strategy/{strategy_id}/config")
def update_strategy_config(strategy_id: str, body: StrategyConfigUpdate):
    """更新策略配置（支持结构化 JSON 或原始 YAML，强 Schema 校验 + 文件锁 + 原子替换）"""
    if body.config is None and body.config_yaml is None:
        raise HTTPException(status_code=400, detail="请提供 config 或 config_yaml")

    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        c.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,))
        strategy = c.fetchone()
        if not strategy:
            raise HTTPException(status_code=404, detail=f"Strategy '{strategy_id}' not found")

        config_path = _strategy_config_target(strategy)

        if body.config is not None:
            if not isinstance(body.config, dict):
                raise HTTPException(status_code=400, detail="配置校验失败: config 必须为字典映射")
            try:
                _check_json_serializable_config(body.config)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=f"配置校验失败: {e}")

            def _build_structured(existing_raw: str, _path: str):
                try:
                    has_existing, existing = _parse_strategy_yaml_strict(existing_raw) if existing_raw else (False, {})
                    if not has_existing:
                        existing = {}
                except yaml.YAMLError:
                    existing = {}
                if not isinstance(existing, dict):
                    existing = {}
                merged = copy.deepcopy(existing)
                for top_key in ("strategy", "buy_rules", "sell_rules", "other_rules"):
                    if top_key in body.config:
                        merged[top_key] = body.config[top_key]
                try:
                    validate_strategy_config(merged)
                except ValueError as e:
                    raise HTTPException(status_code=400, detail=f"配置校验失败: {e}")
                return merged, _dump_strategy_yaml(merged)

            new_hash, parsed_cfg, yaml_to_save, has_backup = _locked_strategy_yaml_update(
                config_path,
                _build_structured,
                expected_hash=body.expected_hash,
            )
        else:
            raw_yaml = body.config_yaml or ""
            try:
                _check_utf8_str(raw_yaml, "策略 YAML")
            except ValueError as e:
                raise HTTPException(status_code=400, detail=f"配置校验失败: {e}")
            try:
                has_doc, parsed_yaml = _parse_strategy_yaml_strict(raw_yaml)
            except yaml.YAMLError as e:
                raise HTTPException(status_code=400, detail=f"Invalid YAML: {e}")
            if not has_doc:
                raise HTTPException(status_code=400, detail="配置校验失败: 策略 YAML 不能为空")
            try:
                validate_strategy_config(parsed_yaml)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=f"配置校验失败: {e}")

            def _build_raw(_existing_raw: str, _path: str):
                return parsed_yaml, raw_yaml

            new_hash, parsed_cfg, yaml_to_save, has_backup = _locked_strategy_yaml_update(
                config_path,
                _build_raw,
                expected_hash=body.expected_hash,
            )

        c.execute("UPDATE strategies SET updated_at = ? WHERE id = ?", (sh_timestamp_str(), strategy_id))
        conn.commit()

        return {
            "status": "success",
            "message": "配置已保存（旧版本已备份为 .bak）",
            "data": {
                "config": parsed_cfg,
                "config_yaml": yaml_to_save,
                "config_hash": new_hash,
                "has_backup": has_backup,
            },
        }


# ── POST /api/strategy/{strategy_id}/rollback ──

@router.post("/strategy/{strategy_id}/rollback")
def rollback_strategy_config(strategy_id: str, body: StrategyRollbackRequest):
    """回滚策略配置：mode='backup' 从 .bak 恢复上一版，mode='default' 恢复默认模板。

    单锁保护：版本哈希校验、读取 .bak、业务校验、原子备份现版与原子替换在同一锁内完成。
    """
    if body.mode not in ("backup", "default"):
        raise HTTPException(status_code=400, detail="mode 必须为 backup 或 default")

    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        c.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,))
        strategy = c.fetchone()
        if not strategy:
            raise HTTPException(status_code=404, detail=f"Strategy '{strategy_id}' not found")

        config_path = _strategy_config_target(strategy)

        def _build_rollback(_existing_raw: str, cfg_path: str):
            if body.mode == "backup":
                _recover_pending_publish_unlocked(cfg_path)
                bak_path = cfg_path + ".bak"
                try:
                    with open(bak_path, "rb") as bf:
                        bak_bytes = bf.read()
                except FileNotFoundError:
                    raise HTTPException(status_code=404, detail="没有可回滚的历史备份 (.bak)")
                try:
                    restored_text = bak_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    raise HTTPException(status_code=400, detail="备份配置校验失败: 备份文件包含无效 UTF-8 字节")
                try:
                    has_doc, parsed = _parse_strategy_yaml_strict(restored_text)
                    if not has_doc:
                        raise ValueError("备份策略配置为空")
                    validate_strategy_config(parsed)
                except (yaml.YAMLError, ValueError) as e:
                    raise HTTPException(status_code=400, detail=f"备份配置校验失败: {e}")
                return parsed, restored_text

            parsed = copy.deepcopy(DEFAULT_DASHU_TEMPLATE)
            parsed["strategy"]["id"] = strategy_id
            parsed["strategy"]["name"] = strategy.get("name") or "大数投资"
            validate_strategy_config(parsed)
            return parsed, _dump_strategy_yaml(parsed)

        new_hash, parsed, restored_text, has_backup = _locked_strategy_yaml_update(
            config_path,
            _build_rollback,
            expected_hash=body.expected_hash,
        )
        c.execute("UPDATE strategies SET updated_at = ? WHERE id = ?", (sh_timestamp_str(), strategy_id))
        conn.commit()

        return {
            "status": "success",
            "message": "已回滚至上一版本" if body.mode == "backup" else "已重置为大数默认参数",
            "data": {
                "config": parsed,
                "config_yaml": restored_text,
                "config_hash": new_hash,
                "has_backup": has_backup,
            },
        }


# ── POST /api/strategy/{strategy_id}/preview ──

@router.post("/strategy/{strategy_id}/preview")
def preview_strategy_endpoint(strategy_id: str, body: StrategyPreviewRequest):
    """Dry-run 试算未保存的新参数对操作建议的影响（不写库）。"""
    try:
        validate_strategy_config(body.config)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"配置校验失败: {e}")

    try:
        import engine as strategy_engine
        data = strategy_engine.preview_strategy(
            strategy_id=strategy_id,
            override_config=body.config,
            account_id=body.account_id or "",
            project_root=PROJECT_ROOT,
        )
        return {"status": "success", "data": data}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"Strategy preview failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# ── POST /api/strategy/{strategy_id}/run ──

@router.post("/strategy/{strategy_id}/run")
def run_strategy_endpoint(strategy_id: str, account_id: Optional[str] = Query(None)):
    """手动运行策略，生成信号和决策。

    - 传入具体 account_id：按该账户持仓与现金精确生成买卖建议；
    - 传入 account_id='all'：依次为所有账户运行并返回汇总；
    - 未传 account_id：若系统仅 1 个账户则自动选用，多账户时返回 400 提示选择账户（防止以 cash=0 产生废单）。
    """
    try:
        import engine as strategy_engine

        target_accounts: list[str] = []
        raw_acc = (account_id or "").strip()

        with get_db() as conn:
            conn.row_factory = dict_factory
            c = conn.cursor()
            c.execute("SELECT id, name FROM accounts ORDER BY created_at")
            all_accounts = c.fetchall()

        if raw_acc.lower() == "all":
            if not all_accounts:
                raise HTTPException(status_code=400, detail="暂无可用账户，请先在账户管理中创建账户")
            target_accounts = [str(a["id"]) for a in all_accounts]
        elif raw_acc:
            target_accounts = [raw_acc]
        else:
            if len(all_accounts) == 1:
                target_accounts = [str(all_accounts[0]["id"])]
            elif len(all_accounts) > 1:
                raise HTTPException(
                    status_code=400,
                    detail="存在多个账户，请先在顶栏选择具体账户（或传 account_id=all 批量运行）",
                )
            else:
                target_accounts = [""]

        if len(target_accounts) == 1:
            acc = target_accounts[0]
            result = strategy_engine.run_strategy(
                strategy_id=strategy_id,
                account_id=acc,
                project_root=PROJECT_ROOT,
            )
            if result.error:
                raise HTTPException(status_code=400, detail=result.error)

            buy_decisions = [d for d in result.decisions if d.action == "BUY"]
            sell_decisions = [d for d in result.decisions if d.action == "SELL"]
            blocked_decisions = [d for d in result.decisions if d.action == "NO_ACTION"]
            buy_signals = [s for s in result.signals if s.signal == "BUY_CANDIDATE"]
            sell_signals = [s for s in result.signals if s.signal == "SELL_CANDIDATE"]

            return {
                "status": "success",
                "message": "策略运行完成",
                "data": {
                    "run_id": result.run_id,
                    "run_date": result.run_date,
                    "account_id": acc or None,
                    "meta": result.meta,
                    "summary": {
                        "total_signals": len([s for s in result.signals if s.signal != "SKIP"]),
                        "buy_candidates": len(buy_signals),
                        "sell_candidates": len(sell_signals),
                        "buy_decisions": len(buy_decisions),
                        "sell_decisions": len(sell_decisions),
                        "blocked": len(blocked_decisions),
                    },
                },
            }

        # 批量多账户运行
        runs_summary = []
        for acc in target_accounts:
            res = strategy_engine.run_strategy(
                strategy_id=strategy_id,
                account_id=acc,
                project_root=PROJECT_ROOT,
            )
            runs_summary.append({
                "account_id": acc,
                "run_id": res.run_id,
                "run_date": res.run_date,
                "error": res.error,
                "meta": res.meta,
            })
        return {
            "status": "success",
            "message": f"已完成 {len(runs_summary)} 个账户的策略运行",
            "data": {"batch": True, "runs": runs_summary},
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Strategy run failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# ── Helpers for reading run_meta ──

def _resolve_run(c, strategy_id: str, account_id: Optional[str], run_id: Optional[int]) -> Optional[dict]:
    if run_id is not None:
        c.execute("SELECT * FROM strategy_runs WHERE id = ? AND strategy_id = ?", (run_id, strategy_id))
        return c.fetchone()
    if account_id:
        c.execute("""
            SELECT * FROM strategy_runs
            WHERE strategy_id = ? AND account_id = ?
            ORDER BY created_at DESC, id DESC LIMIT 1
        """, (strategy_id, account_id))
    else:
        c.execute("""
            SELECT * FROM strategy_runs
            WHERE strategy_id = ?
            ORDER BY created_at DESC, id DESC LIMIT 1
        """, (strategy_id,))
    return c.fetchone()


def _parse_run_meta(run_row: Optional[dict]) -> dict:
    if not run_row:
        return {}
    raw = run_row.get("meta_json")
    if raw:
        try:
            return json.loads(raw)
        except Exception:
            pass
    return {
        "run_date": run_row.get("run_date"),
        "account_id": run_row.get("account_id"),
    }


# ── GET /api/strategy/{strategy_id}/signals ──

@router.get("/strategy/{strategy_id}/signals")
def get_strategy_signals(
    strategy_id: str,
    account_id: Optional[str] = Query(None),
    run_id: Optional[int] = Query(None),
    signal_filter: Optional[str] = Query(None, alias="signal"),
):
    """获取策略信号列表（默认最近一次运行）"""
    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()

        run_row = _resolve_run(c, strategy_id, account_id, run_id)
        if not run_row:
            return {"status": "success", "data": [], "run_id": None, "run_meta": {}}
        resolved_run_id = run_row["id"]

        query = "SELECT * FROM strategy_signals WHERE run_id = ?"
        params: list[Any] = [resolved_run_id]
        if signal_filter:
            query += " AND signal = ?"
            params.append(signal_filter)
        query += " ORDER BY score DESC"

        c.execute(query, params)
        rows = c.fetchall()

        for row in rows:
            if row.get("explain_json"):
                try:
                    row["explain"] = json.loads(row["explain_json"])
                except Exception:
                    row["explain"] = {}

        return {
            "status": "success",
            "data": rows,
            "run_id": resolved_run_id,
            "run_meta": _parse_run_meta(run_row),
        }


# ── GET /api/strategy/{strategy_id}/decisions ──

@router.get("/strategy/{strategy_id}/decisions")
def get_strategy_decisions(
    strategy_id: str,
    account_id: Optional[str] = Query(None),
    run_id: Optional[int] = Query(None),
):
    """获取策略决策列表（默认最近一次运行）"""
    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()

        run_row = _resolve_run(c, strategy_id, account_id, run_id)
        if not run_row:
            return {"status": "success", "data": [], "run_id": None, "run_meta": {}}
        resolved_run_id = run_row["id"]

        c.execute("""
            SELECT * FROM strategy_decisions
            WHERE run_id = ?
            ORDER BY
                CASE action WHEN 'SELL' THEN 0 WHEN 'BUY' THEN 1 ELSE 2 END,
                priority DESC,
                id ASC
        """, (resolved_run_id,))
        rows = c.fetchall()

        for row in rows:
            if not row.get("status"):
                row["status"] = "pending"
            if row.get("explain_json"):
                try:
                    row["explain"] = json.loads(row["explain_json"])
                except Exception:
                    row["explain"] = {}

        return {
            "status": "success",
            "data": rows,
            "run_id": resolved_run_id,
            "run_meta": _parse_run_meta(run_row),
        }


# ── GET /api/strategy/{strategy_id}/runs ──

@router.get("/strategy/{strategy_id}/runs")
def get_strategy_runs(
    strategy_id: str,
    account_id: Optional[str] = Query(None),
    limit: int = Query(20, ge=1, le=100),
):
    """获取策略运行历史（可按 account_id 过滤，包含 parsed meta）"""
    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        if account_id:
            c.execute("""
                SELECT * FROM strategy_runs
                WHERE strategy_id = ? AND account_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
            """, (strategy_id, account_id, limit))
        else:
            c.execute("""
                SELECT * FROM strategy_runs
                WHERE strategy_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
            """, (strategy_id, limit))
        rows = c.fetchall()
        for r in rows:
            r["meta"] = _parse_run_meta(r)
        return {"status": "success", "data": rows}


# ── GET /api/strategy/inspect/{account_id} & POST .../ai-diagnose ──

@router.get("/strategy/inspect/{account_id}")
def inspect_account_dashu(
    account_id: str,
    max_industry_pct: Optional[float] = Query(None, ge=1.0, le=20.0),
    max_total_pos_pct: Optional[float] = Query(None, ge=30.0, le=100.0),
    min_roe_buy: float = Query(10.0, ge=0.0, le=30.0),
    min_roe_add: float = Query(8.0, ge=0.0, le=30.0),
):
    """大数投资 4 步账户全量巡检（严格只读，默认读取已保存的 dashu_v1.yaml 规则）。"""
    from web.backend.services.dashu_inspector import inspect_account
    try:
        return inspect_account(
            account_id=account_id,
            max_industry_pct=max_industry_pct,
            max_total_pos_pct=max_total_pos_pct,
            min_roe_buy=min_roe_buy,
            min_roe_add=min_roe_add,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        logger.exception("inspect_account_dashu failed for %s", account_id)
        raise HTTPException(status_code=500, detail=f"账户巡检失败: {exc}")


@router.post("/strategy/inspect/{account_id}/ai-diagnose")
def diagnose_account_dashu_ai(
    account_id: str,
    max_industry_pct: Optional[float] = Query(None, ge=1.0, le=20.0),
    max_total_pos_pct: Optional[float] = Query(None, ge=30.0, le=100.0),
    min_roe_buy: float = Query(10.0, ge=0.0, le=30.0),
    min_roe_add: float = Query(8.0, ge=0.0, le=30.0),
    expected_snapshot_hash: Optional[str] = Query(None, min_length=8, max_length=64),
):
    """基于 4 步巡检精确快照，调用 Antigravity 生成只读深度诊断与排雷报告。"""
    from web.backend.services.dashu_inspector import (
        compute_inspection_snapshot_hash,
        inspect_account,
        run_ai_diagnosis,
    )
    try:
        snapshot = inspect_account(
            account_id=account_id,
            max_industry_pct=max_industry_pct,
            max_total_pos_pct=max_total_pos_pct,
            min_roe_buy=min_roe_buy,
            min_roe_add=min_roe_add,
        )
        actual_hash = snapshot.get("snapshot_hash") or compute_inspection_snapshot_hash(snapshot)
        if expected_snapshot_hash and expected_snapshot_hash != actual_hash:
            raise HTTPException(
                status_code=409,
                detail="巡检快照已随最新行情、持仓或策略规则发生变化，请先刷新巡检后再发起 AI 诊断",
            )
        return run_ai_diagnosis(snapshot)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        logger.exception("diagnose_account_dashu_ai failed for %s", account_id)
        raise HTTPException(status_code=500, detail=f"AI 深度诊断失败: {exc}")


class ListAiDiagnoseRequest(BaseModel):
    account_id: Optional[str] = None
    filter_summary: Optional[str] = None
    total_count: Optional[int] = None
    sort_summary: Optional[str] = None
    items: list[Dict[str, Any]]


@router.post("/strategy/ai-diagnose/watchlist")
def diagnose_watchlist_ai(req: ListAiDiagnoseRequest):
    """针对当前自选股列表（结合选中账户行业/仓位上下文）生成只读 AI 深度诊断报告。"""
    if not req.items:
        raise HTTPException(status_code=400, detail="当前自选股列表为空，无法生成诊断报告")
    from web.backend.services.dashu_inspector import run_watchlist_ai_diagnosis
    try:
        return run_watchlist_ai_diagnosis(
            items=req.items,
            account_id=req.account_id,
            filter_summary=req.filter_summary,
            total_count=req.total_count,
            sort_summary=req.sort_summary,
        )
    except Exception as exc:
        logger.exception("diagnose_watchlist_ai failed")
        raise HTTPException(status_code=500, detail=f"自选股 AI 诊断失败: {exc}")


@router.post("/strategy/ai-diagnose/stock-pool")
def diagnose_stock_pool_ai(req: ListAiDiagnoseRequest):
    """针对当前估值选股筛选结果（结合选中账户行业缺口）生成只读 AI 深度诊断报告。"""
    if not req.items:
        raise HTTPException(status_code=400, detail="当前筛选结果为空，无法生成诊断报告")
    from web.backend.services.dashu_inspector import run_stock_pool_ai_diagnosis
    try:
        return run_stock_pool_ai_diagnosis(
            items=req.items,
            account_id=req.account_id,
            filter_summary=req.filter_summary,
            total_count=req.total_count,
            sort_summary=req.sort_summary,
        )
    except Exception as exc:
        logger.exception("diagnose_stock_pool_ai failed")
        raise HTTPException(status_code=500, detail=f"估值选股 AI 诊断失败: {exc}")
