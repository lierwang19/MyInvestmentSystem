# -*- coding: utf-8 -*-
"""
System Settings API - 系统设置接口
Provides CRUD for system-wide settings (PB params, theme, font)
"""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, BeforeValidator
from typing import Annotated, Any, Callable, Dict, List, Optional
from web.backend import file_lock as fcntl
import hashlib
import json
import math
import os
import shutil
import sys
import tempfile
import yaml


def _reject_bool_float(v):
    if isinstance(v, bool) or type(v).__name__ == "bool_":
        raise ValueError("布尔值不能作为数值字段")
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"非法数值: {v!r}") from exc
    if not math.isfinite(f):
        raise ValueError(f"数值必须为有限实数: {v!r}")
    return f


StrictFiniteFloat = Annotated[float, BeforeValidator(_reject_bool_float)]

from web.backend.config import PROJECT_ROOT
from web.backend.database import get_db, get_db_readonly
from web.backend.response import StrictJSONRoute
from web.backend.security import require_admin_token
from web.backend.time_utils import sh_timestamp_str

_DEFAULT_GET_DB = get_db

router = APIRouter(dependencies=[Depends(require_admin_token)], route_class=StrictJSONRoute)

SENSITIVE_SETTINGS = {"tushare_token", "llm_api_key"}


def _serialize_setting(key: str, value: str, description: str):
    if key in SENSITIVE_SETTINGS:
        return {
            "value": "",
            "description": description,
            "masked": True,
            "has_value": bool(value),
        }
    return {
        "value": value,
        "description": description,
    }

class SettingUpdate(BaseModel):
    value: str

class SettingsBatch(BaseModel):
    settings: Dict[str, str]

class ScoringRulesUpdate(BaseModel):
    content: str  # Raw YAML string
    expected_hash: Optional[str] = None

@router.get("/settings")
def get_all_settings():
    """Get all system settings"""
    with get_db() as conn:
        c = conn.cursor()
        c.execute('SELECT key, value, description FROM system_settings')
        rows = c.fetchall()

    settings = {}
    for row in rows:
        settings[row["key"]] = _serialize_setting(row["key"], row["value"], row["description"])

    return {"status": "success", "data": settings}

# ⚠️ 必须在 /settings/{key} 之前定义，否则会被参数路由拦截
@router.get("/settings/scoring-rules")
def get_scoring_rules():
    """读取 scoring.yaml 原始内容及版本哈希（加锁读取；仅当现版完整校验通过时才执行挂起 .bak 恢复）"""
    yaml_path = os.path.join(PROJECT_ROOT, "config", "scoring.yaml")
    yaml_dir = os.path.dirname(yaml_path) or "."
    lock_path = os.path.join(yaml_dir, f".{os.path.basename(yaml_path)}.lock")
    try:
        lock_file = open(lock_path, "a+", encoding="utf-8")
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="scoring.yaml 文件不存在")
    with lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            try:
                with open(yaml_path, "r", encoding="utf-8") as f:
                    content = f.read()
            except FileNotFoundError:
                raise HTTPException(status_code=404, detail="scoring.yaml 文件不存在")
            except UnicodeDecodeError as e:
                raise HTTPException(status_code=400, detail=f"scoring.yaml 文件编码无效（非合法 UTF-8）: {e}")
            try:
                _load_and_validate_scoring_yaml_dict(content)
                _recover_pending_publish_unlocked(yaml_path)
            except HTTPException:
                pass
            return {
                "status": "success",
                "content": content,
                "config_hash": _scoring_yaml_hash(content),
            }
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _is_finite_num(val) -> bool:
    if isinstance(val, bool) or type(val).__name__ == "bool_":
        return False
    if not isinstance(val, (int, float)):
        return False
    try:
        return math.isfinite(float(val))
    except (OverflowError, TypeError, ValueError):
        return False


def _normalize_yaml_newlines(raw_text: str) -> str:
    return (raw_text or "").replace("\r\n", "\n").replace("\r", "\n")


def _check_utf8_str(value: str, label: str) -> None:
    """要求字符串可严格 UTF-8 编码，拒绝孤立代理字符导致序列化的异常。"""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{label}包含无法 UTF-8 编码的非法字符: {exc}") from exc


def _check_scoring_json_utf8(obj: Any, _seen: Optional[set[int]] = None) -> None:
    """递归校验打分配置不含非有限浮点（NaN/Infinity）、孤立代理字符、二进制字节、非法字典键及 YAML 循环引用。"""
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
                _check_scoring_json_utf8(v, _seen)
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
                _check_scoring_json_utf8(item, _seen)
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


def _parse_scoring_yaml_strict(yaml_text: str) -> tuple[bool, Any]:
    """解析打分 YAML，严格区分空文档与显式文档节点并归一化构造异常。"""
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


def _validate_tiers_list(items, *, label: str, key_name: str) -> None:
    if not isinstance(items, list) or not items:
        raise ValueError(f"{label} 必须为非空列表")
    else_count = 0
    thresholds: List[float] = []
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            raise ValueError(f"{label}[{idx}] 必须是映射 (dict)")
        if "else" in entry:
            if key_name in entry:
                raise ValueError(f"{label}[{idx}] 不能同时包含 {key_name} 和 else")
            if not _is_finite_num(entry["else"]) or not (0.0 <= float(entry["else"]) <= 100.0):
                raise ValueError(f"{label}[{idx}].else 必须为 [0, 100] 内的有限数值")
            else_count += 1
        else:
            if key_name not in entry or "score" not in entry:
                raise ValueError(f"{label}[{idx}] 必须包含 {key_name} 和 score")
            thr = entry[key_name]
            sc = entry["score"]
            if not _is_finite_num(thr) or float(thr) < 0.0:
                raise ValueError(f"{label}[{idx}].{key_name} 必须为非负有限数值，当前: {thr!r}")
            if not _is_finite_num(sc) or not (0.0 <= float(sc) <= 100.0):
                raise ValueError(f"{label}[{idx}].score 必须为 [0, 100] 内的有限数值，当前: {sc!r}")
            thresholds.append(float(thr))
    if not thresholds:
        raise ValueError(f"{label} 至少需要保留 1 个有效分档")
    if else_count != 1:
        raise ValueError(f"{label} 必须包含且仅包含 1 个 else 兜底分档（当前 {else_count} 个）")
    for idx in range(1, len(thresholds)):
        if thresholds[idx] <= thresholds[idx - 1]:
            raise ValueError(f"{label} 的 {key_name} 阈值必须严格递增")


def _validate_scoring_yaml(cfg: dict):
    """完整业务结构校验（所有 scoring.yaml 写入口共用），失败时抛出 ValueError。"""
    if not isinstance(cfg, dict):
        raise ValueError("scoring.yaml 顶层必须是 dict")
    _check_scoring_json_utf8(cfg)

    if "positives" not in cfg:
        raise ValueError("缺少必需字段: positives")

    positives = cfg["positives"]
    if not isinstance(positives, dict):
        raise ValueError("positives 必须是 dict")

    # positives.weights：必须存在且包含 pb / pe_ttm，全部为有限 [0, 1] 数值且总和为 1
    weights = positives.get("weights")
    if not isinstance(weights, dict):
        raise ValueError("positives.weights 必须是 dict")
    for w in ("pb", "pe_ttm"):
        if w not in weights:
            raise ValueError(f"positives.weights 缺少字段: {w}")
    for wk, wv in weights.items():
        if not _is_finite_num(wv) or float(wv) < 0.0 or float(wv) > 1.0:
            raise ValueError(f"positives.weights.{wk} 必须是 [0, 1] 内的有限数值，当前: {wv!r}")
    w_sum = (
        float(weights["pb"])
        + float(weights["pe_ttm"])
        + float(weights.get("distance_from_1y_low", 0.0))
    )
    if not math.isfinite(w_sum) or abs(w_sum - 1.0) > 1e-3:
        raise ValueError(f"positives.weights 权重之和必须等于 1.0（当前为 {w_sum:.4f}）")

    # 必需核心因子段完整检查：禁止删除 positives.pb / pe_ttm / distance_from_1y_low（即使权重为 0 仍会被消费）
    for req_factor in ("pb", "pe_ttm", "distance_from_1y_low"):
        if req_factor not in positives or not isinstance(positives.get(req_factor), dict):
            raise ValueError(f"positives 缺少必需因子配置段: {req_factor}")

    # 各因子（weights 除外）必须为 dict，严禁跳过非 dict 节点，且所有子字段必须类型合法
    valid_directions = {"lower_better", "higher_better"}
    valid_tiers_modes = {"additive", "ratio"}
    for factor_name, factor_cfg in positives.items():
        if factor_name == "weights":
            continue
        if not isinstance(factor_cfg, dict):
            raise ValueError(f"positives.{factor_name} 必须是 dict，当前: {type(factor_cfg).__name__}")

        for str_key in ("field", "industry_field_for_anchor"):
            if str_key in factor_cfg:
                sv = factor_cfg.get(str_key)
                if not isinstance(sv, str) or not sv.strip():
                    raise ValueError(f"positives.{factor_name}.{str_key} 必须为非空字符串")

        if "ignore_if_le_zero" in factor_cfg and not isinstance(factor_cfg.get("ignore_if_le_zero"), bool):
            raise ValueError(f"positives.{factor_name}.ignore_if_le_zero 必须为布尔值")

        if "direction" in factor_cfg:
            direction = factor_cfg.get("direction")
            if not isinstance(direction, str) or direction not in valid_directions:
                raise ValueError(
                    f"positives.{factor_name}.direction 非法值: {direction!r}，"
                    f"允许值: {sorted(valid_directions)}"
                )
        else:
            direction = None

        if "tiers_mode" in factor_cfg:
            tiers_mode = factor_cfg.get("tiers_mode")
            if not isinstance(tiers_mode, str) or tiers_mode not in valid_tiers_modes:
                raise ValueError(
                    f"positives.{factor_name}.tiers_mode 非法值: {tiers_mode!r}，"
                    f"允许值: {sorted(valid_tiers_modes)}"
                )

        is_anchor_factor = factor_name in ("pb", "pe_ttm") or any(
            k in factor_cfg for k in ("anchor_default", "anchors_by_industry", "tiers")
        )
        if is_anchor_factor:
            if factor_name in ("pb", "pe_ttm") or "anchor_default" in factor_cfg:
                anchor_default = factor_cfg.get("anchor_default")
                if not _is_finite_num(anchor_default) or float(anchor_default) <= 0.0:
                    raise ValueError(
                        f"positives.{factor_name}.anchor_default 非法值: {anchor_default!r}，"
                        f"必须为大于 0 的有限数值"
                    )

            if "anchors_by_industry" in factor_cfg:
                anchors = factor_cfg.get("anchors_by_industry")
                if not isinstance(anchors, dict):
                    raise ValueError(f"positives.{factor_name}.anchors_by_industry 必须是 dict")
                for ak, av in anchors.items():
                    if not isinstance(ak, str) or not ak.strip():
                        raise ValueError(f"positives.{factor_name}.anchors_by_industry 键名必须为非空字符串")
                    if not _is_finite_num(av) or float(av) <= 0.0:
                        raise ValueError(
                            f"positives.{factor_name}.anchors_by_industry.{ak!r} 非法值: {av!r}，"
                            f"必须为大于 0 的有限数值"
                        )

            if "tiers" in factor_cfg or factor_name in ("pb", "pe_ttm"):
                _validate_tiers_list(
                    factor_cfg.get("tiers"),
                    label=f"positives.{factor_name}.tiers",
                    key_name="delta",
                )

        if factor_name == "distance_from_1y_low" or "buckets" in factor_cfg:
            raw_buckets = factor_cfg.get("buckets")
            if not isinstance(raw_buckets, list) or not raw_buckets:
                raise ValueError(f"positives.{factor_name}.buckets 必须为非空列表")
            bucket_key = "min" if direction == "higher_better" and any(
                isinstance(b, dict) and "min" in b for b in raw_buckets
            ) else "max"
            _validate_tiers_list(
                raw_buckets,
                label=f"positives.{factor_name}.buckets",
                key_name=bucket_key,
            )

    # 别名映射字典类型检查
    for alias_key in ("l2_aliases", "l2_alias_map"):
        if alias_key in cfg:
            am = cfg[alias_key]
            if not isinstance(am, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in am.items()
            ):
                raise ValueError(f"{alias_key} 必须是字符串到字符串的 dict")

    # 可选顶层配置段：一旦声明就必须是 dict，严禁为 null/标量导致打分 .get() 崩溃
    for section_key in ("outputs", "negatives", "exclusions", "major_events", "universe"):
        if section_key in cfg and not isinstance(cfg[section_key], dict):
            raise ValueError(f"{section_key} 必须是 dict，不能为 {type(cfg[section_key]).__name__}")

    outputs = cfg.get("outputs")
    if outputs is not None:
        if "min_total_score" in outputs:
            min_sc = outputs.get("min_total_score")
            if not _is_finite_num(min_sc) or not (0.0 <= float(min_sc) <= 100.0):
                raise ValueError(f"outputs.min_total_score 必须为 [0, 100] 内的有限数值，当前: {min_sc!r}")
        for ok in ("file_scored", "file_three_pos", "file_rejected"):
            if ok in outputs and (not isinstance(outputs[ok], str) or not outputs[ok].strip()):
                raise ValueError(f"outputs.{ok} 必须为非空字符串")

    negatives = cfg.get("negatives")
    if negatives is not None:
        if "treat_missing_as_pass" in negatives and not isinstance(negatives["treat_missing_as_pass"], bool):
            raise ValueError("negatives.treat_missing_as_pass 必须是布尔值")
        if "debt_ratio" in negatives:
            dr = negatives.get("debt_ratio")
            if not isinstance(dr, dict):
                raise ValueError("negatives.debt_ratio 必须是 dict")
            if "condition" in dr:
                cond = dr.get("condition")
                if not isinstance(cond, str) or cond not in {"below_industry_median", "disabled"}:
                    raise ValueError(f"negatives.debt_ratio.condition 非法值: {cond!r}")
            for sk in ("field_pct", "by_industry_field", "source_file"):
                if sk in dr and (not isinstance(dr[sk], str) or not dr[sk].strip()):
                    raise ValueError(f"negatives.debt_ratio.{sk} 必须为非空字符串")
        for rname in ("goodwill_intangibles", "controller_pledge"):
            if rname in negatives:
                rcfg = negatives.get(rname)
                if not isinstance(rcfg, dict):
                    raise ValueError(f"negatives.{rname} 必须是 dict")
                if "max_pct" in rcfg:
                    mp = rcfg.get("max_pct")
                    if not _is_finite_num(mp) or not (0.0 <= float(mp) <= 100.0):
                        raise ValueError(f"negatives.{rname}.max_pct 必须为 [0, 100] 内的有限数值")
                for sk in ("field_pct", "source_file"):
                    if sk in rcfg and (not isinstance(rcfg[sk], str) or not rcfg[sk].strip()):
                        raise ValueError(f"negatives.{rname}.{sk} 必须为非空字符串")

    exclusions = cfg.get("exclusions")
    if exclusions is not None:
        if "exclude_if_st_in_name" in exclusions and not isinstance(exclusions["exclude_if_st_in_name"], bool):
            raise ValueError("exclusions.exclude_if_st_in_name 必须是布尔值")
        for ek in ("min_price", "min_market_cap"):
            if ek in exclusions:
                ev = exclusions.get(ek)
                if not _is_finite_num(ev) or float(ev) < 0.0:
                    raise ValueError(f"exclusions.{ek} 必须为非负有限数值")

    major_events = cfg.get("major_events")
    if major_events is not None:
        for sk in ("st_flag_field", "major_flag_field", "source_file"):
            if sk in major_events and (not isinstance(major_events[sk], str) or not major_events[sk].strip()):
                raise ValueError(f"major_events.{sk} 必须为非空字符串")
        if "keywords" in major_events:
            kws = major_events.get("keywords")
            if not isinstance(kws, list) or not all(isinstance(k, str) for k in kws):
                raise ValueError("major_events.keywords 必须是字符串列表")
        if "text_fields" in major_events:
            tfs = major_events.get("text_fields")
            if not isinstance(tfs, list) or not all(isinstance(tf, str) and tf.strip() for tf in tfs):
                raise ValueError("major_events.text_fields 必须是非空字符串列表")

    universe = cfg.get("universe")
    if universe is not None:
        for sk in ("base_file", "enriched_file", "db_path", "risk_file"):
            if sk in universe and (not isinstance(universe[sk], str) or not universe[sk].strip()):
                raise ValueError(f"universe.{sk} 必须为非空字符串")


def _parse_safe_scoring_yaml_mapping(raw_text: str) -> dict:
    """解析并校验 scoring.yaml 为非空且严格 UTF-8/JSON 安全的 YAML 映射（不强制业务段），失败统一抛 HTTP 400。"""
    norm = _normalize_yaml_newlines(raw_text)
    try:
        _check_utf8_str(norm, "scoring.yaml 内容")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"配置内容编码错误: {e}")
    try:
        has_doc, cfg = _parse_scoring_yaml_strict(norm)
    except yaml.YAMLError as e:
        raise HTTPException(status_code=400, detail=f"YAML 语法错误: {e}")
    if not has_doc or not isinstance(cfg, dict) or not cfg:
        raise HTTPException(status_code=400, detail="scoring.yaml 顶层必须是非空 YAML 映射（dict）")
    try:
        _check_scoring_json_utf8(cfg)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"配置结构错误: {e}")
    return cfg


def _load_and_validate_scoring_yaml_dict(raw_text: str) -> dict:
    """统一解析并完整校验 scoring.yaml，将编码、语法/构造、非映射及结构错误统一映射为 HTTP 400。"""
    cfg = _parse_safe_scoring_yaml_mapping(raw_text)
    try:
        _validate_scoring_yaml(cfg)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"配置结构错误: {e}")
    return cfg


def _locked_read_valid_scoring_yaml(yaml_path: str) -> tuple[str, dict, str]:
    """在同一文件锁内先读取并完整校验现版 scoring.yaml，校验通过后再执行挂起 .bak 恢复，防止损坏现版先覆盖 .bak。"""
    yaml_dir = os.path.dirname(yaml_path) or "."
    lock_path = os.path.join(yaml_dir, f".{os.path.basename(yaml_path)}.lock")
    try:
        lock_file = open(lock_path, "a+", encoding="utf-8")
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="scoring.yaml 文件不存在")
    with lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            try:
                with open(yaml_path, "r", encoding="utf-8") as f:
                    raw_yaml_text = f.read()
            except FileNotFoundError:
                raise HTTPException(status_code=404, detail="scoring.yaml 文件不存在")
            except UnicodeDecodeError as e:
                raise HTTPException(status_code=400, detail=f"scoring.yaml 文件编码无效（非合法 UTF-8）: {e}")
            cfg = _load_and_validate_scoring_yaml_dict(raw_yaml_text)
            _recover_pending_publish_unlocked(yaml_path)
            return raw_yaml_text, cfg, _scoring_yaml_hash(raw_yaml_text)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _scoring_yaml_hash(raw_text: str) -> str:
    return hashlib.sha256(_normalize_yaml_newlines(raw_text).encode("utf-8")).hexdigest()[:16]


def _atomic_write_text(target_path: str, content: str) -> None:
    target_dir = os.path.dirname(target_path) or "."
    tmp_fd, tmp_path = tempfile.mkstemp(dir=target_dir, suffix=".tmp")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(_normalize_yaml_newlines(content))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _recover_pending_publish_unlocked(target_path: str) -> bool:
    """在已持有目标文件锁的前提下，先严查 .bak 与 .bak.pending 元数据，再核对日志与现版哈希：

    - 若现版 SHA-256 == expected_live_sha256：说明上次先替换现版已提交而 .bak 未发布，原子补写 prev_content 到 .bak；
    - 否则（崩溃在替换现版之前，或已成功回滚）：绝不覆盖已有 .bak，仅清理过期的 .bak.pending。
    """
    try:
        os.stat(target_path + ".bak")
    except FileNotFoundError:
        pass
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
        try:
            live_sha = hashlib.sha256(_normalize_yaml_newlines(raw_live.decode("utf-8")).encode("utf-8")).hexdigest()
        except UnicodeDecodeError:
            live_sha = hashlib.sha256(raw_live).hexdigest()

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
    target_dir = os.path.dirname(target_path) or "."
    lock_path = os.path.join(target_dir, f".{os.path.basename(target_path)}.lock")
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

    target_dir = os.path.dirname(target_path) or "."
    norm_new = _normalize_yaml_newlines(new_content)
    norm_old = _normalize_yaml_newlines(existing_content) if existing_content is not None else None
    if norm_old is not None and norm_new == norm_old:
        if existing_content != norm_new:
            _atomic_write_text(target_path, norm_new)
        return
    tmp_live_fd, tmp_live_path = tempfile.mkstemp(dir=target_dir, suffix=".live.tmp")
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
            tmp_pend_fd, tmp_pend_path = tempfile.mkstemp(dir=target_dir, suffix=".pending.tmp")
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

            tmp_bak_fd, tmp_bak_path = tempfile.mkstemp(dir=target_dir, suffix=".bak.tmp")
            with os.fdopen(tmp_bak_fd, "w", encoding="utf-8", newline="\n") as bf:
                bf.write(norm_old)
                bf.flush()
                os.fsync(bf.fileno())

            tmp_res_fd, tmp_restore_path = tempfile.mkstemp(dir=target_dir, suffix=".restore.tmp")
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
                # 第二步 .bak 发布失败：立即尝试原子回滚现版；仅在回滚确认成功后才清理 .bak.pending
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
    """使用同目录临时文件 + os.replace 原子发布 .bak，避免并发读者读到半写入备份。"""
    with open(src_path, "r", encoding="utf-8") as rf:
        raw = rf.read()
    _atomic_write_text(bak_path, raw)


def _require_matching_hash(cur_hash: str, expected_hash: Optional[str]) -> None:
    clean_expected = (expected_hash or "").strip()
    if not clean_expected:
        raise HTTPException(
            status_code=409,
            detail="缺少配置版本校验码 (expected_hash)，请先刷新页面获取最新版本后再保存",
        )
    if clean_expected != cur_hash:
        raise HTTPException(
            status_code=409,
            detail="scoring.yaml 已被其他页面或操作更新，请先刷新页面再保存",
        )


def locked_scoring_yaml_update(
    mutate_fn: Callable[[dict], None],
    expected_hash: Optional[str] = None,
) -> str:
    """在共用文件锁保护下执行 scoring.yaml 的「读→强制版本校验→修改→完整校验→原子备份→原子替换」。

    返回更新后的新内容哈希（前 16 位 SHA256）。
    """
    yaml_path = os.path.join(PROJECT_ROOT, "config", "scoring.yaml")
    yaml_dir = os.path.dirname(yaml_path)
    lock_path = os.path.join(yaml_dir, ".scoring.yaml.lock")
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            try:
                with open(yaml_path, "r", encoding="utf-8") as f:
                    raw_text = f.read()
            except FileNotFoundError:
                raise HTTPException(status_code=404, detail="scoring.yaml 文件不存在")
            except UnicodeDecodeError as e:
                raise HTTPException(status_code=400, detail=f"scoring.yaml 文件编码无效（非合法 UTF-8）: {e}")
            cfg = _load_and_validate_scoring_yaml_dict(raw_text)
            cur_hash = _scoring_yaml_hash(raw_text)
            _require_matching_hash(cur_hash, expected_hash)
            _recover_pending_publish_unlocked(yaml_path)

            mutate_fn(cfg)

            try:
                _validate_scoring_yaml(cfg)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=f"配置结构错误: {e}")

            new_text = _normalize_yaml_newlines(
                yaml.dump(cfg, allow_unicode=True, default_flow_style=False, sort_keys=False)
            )
            try:
                _atomic_replace_with_backup(yaml_path, new_text, raw_text)
            except OSError:
                raise
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"写入配置失败: {e}")

            return _scoring_yaml_hash(new_text)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


@router.put("/settings/scoring-rules")
def update_scoring_rules(data: ScoringRulesUpdate):
    """保存 scoring.yaml（先执行完整语法与业务校验，单锁内强制版本校验 + 崩溃安全原子替换与备份）"""
    norm_content = _normalize_yaml_newlines(data.content)
    _load_and_validate_scoring_yaml_dict(norm_content)

    yaml_path = os.path.join(PROJECT_ROOT, "config", "scoring.yaml")
    yaml_dir = os.path.dirname(yaml_path)
    lock_path = os.path.join(yaml_dir, ".scoring.yaml.lock")
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            existing_raw: Optional[str] = None
            try:
                with open(yaml_path, "r", encoding="utf-8") as rf:
                    existing_raw = rf.read()
            except FileNotFoundError:
                existing_raw = None
            except UnicodeDecodeError as e:
                raise HTTPException(status_code=400, detail=f"现版 scoring.yaml 文件编码无效（非合法 UTF-8）: {e}")
            if existing_raw is not None:
                cur_hash = _scoring_yaml_hash(existing_raw)
                _require_matching_hash(cur_hash, data.expected_hash)
            elif (data.expected_hash or "").strip():
                raise HTTPException(
                    status_code=409,
                    detail="scoring.yaml 不存在或状态已变更，请刷新后重试",
                )
            _recover_pending_publish_unlocked(yaml_path)
            try:
                _atomic_replace_with_backup(yaml_path, norm_content, existing_raw)
            except OSError:
                raise
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"写入配置失败: {e}")
            new_hash = _scoring_yaml_hash(norm_content)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    return {
        "status": "success",
        "message": "scoring.yaml 已保存（原文件已备份为 .bak）",
        "config_hash": new_hash,
    }


# ⚠️ pb-anchors 路由必须放在 /settings/{key} 之前，否则会被参数路由拦截

class PbAnchorsUpdate(BaseModel):
    anchor_default: StrictFiniteFloat
    anchors: Dict[str, StrictFiniteFloat]  # key 是 anchor_key（anchor_industry 语义），value 必须 > 0
    expected_hash: Optional[str] = None


def _load_scoring_helper():
    try:
        import scoring as scoring_mod
    except ModuleNotFoundError:
        from web.backend.config import resolve_bundled_path
        scoring_dir = resolve_bundled_path("scripts", "scoring")
        if scoring_dir not in sys.path:
            sys.path.append(scoring_dir)
        import scoring as scoring_mod
    return scoring_mod


@router.get("/settings/pb-anchors")
def get_pb_anchors():
    """获取行业锚点 PB 配置（按 l1/l2 分组展示，复用统一锚点解析并返回版本哈希）"""
    from web.backend.database import get_db

    # 1. 读取 scoring.yaml（加锁先完整校验，再执行挂起 .bak 恢复）
    yaml_path = os.path.join(PROJECT_ROOT, "config", "scoring.yaml")
    _raw_yaml_text, cfg, config_hash = _locked_read_valid_scoring_yaml(yaml_path)

    scoring_mod = _load_scoring_helper()
    l2_aliases = scoring_mod.get_config_l2_aliases(cfg)
    pb_cfg = (cfg.get("positives") or {}).get("pb") or {}
    anchor_default = float(pb_cfg.get("anchor_default", 1.0))
    pb_ind_field = pb_cfg.get("industry_field_for_anchor", "anchor_industry")
    anchors_by_industry = pb_cfg.get("anchors_by_industry") or {}

    # 2. 从 stock_industry 表获取行业层级
    try:
        with get_db() as conn:
            count_row = conn.execute("SELECT COUNT(*) FROM stock_industry").fetchone()
            db_count = count_row[0] if count_row else 0
    except Exception:
        db_count = 0

    if db_count == 0:
        return {
            "status": "success",
            "anchor_default": anchor_default,
            "industries": [],
            "config_hash": config_hash,
            "warning": "请先同步行业分类数据",
        }

    with get_db() as conn:
        rows = conn.execute(
            "SELECT DISTINCT tdx_l1, tdx_l2, anchor_industry "
            "FROM stock_industry "
            "WHERE tdx_l1 != '' AND tdx_l2 != '' "
            "ORDER BY tdx_l1, tdx_l2"
        ).fetchall()

    # 3. 按 l1 分组，构建返回结构（复用统一锚点解析）
    groups: dict = {}
    l1_order: list = []
    for row in rows:
        l1 = row["tdx_l1"]
        l2 = row["tdx_l2"]
        ak = row["anchor_industry"] or l2  # anchor_key = anchor_industry

        if l1 not in groups:
            groups[l1] = []
            l1_order.append(l1)

        anchor_val, matched_key, fallback_src = scoring_mod.resolve_industry_anchor_detail(
            {"anchor_industry": ak, "tdx_l2": l2, "tdx_l1": l1},
            pb_ind_field,
            anchors_by_industry,
            l2_aliases,
            anchor_default,
        )
        if ak in anchors_by_industry:
            source = "explicit"
        elif matched_key is not None:
            source = "fallback"
        else:
            source = "default"

        groups[l1].append({
            "l2": l2,
            "anchor_key": ak,
            "anchor": float(anchor_val),
            "source": source,
            "matched_key": matched_key,
            "fallback_source": fallback_src,
        })

    industries = [{"l1": l1, "children": groups[l1]} for l1 in l1_order]

    return {
        "status": "success",
        "anchor_default": anchor_default,
        "industries": industries,
        "config_hash": config_hash,
    }


@router.put("/settings/pb-anchors")
def update_pb_anchors(data: PbAnchorsUpdate):
    """更新 scoring.yaml 中的 positives.pb 锚点子树（共用文件锁 + 强制版本校验 + 原子替换）"""
    if not _is_finite_num(data.anchor_default) or float(data.anchor_default) <= 0:
        raise HTTPException(status_code=400, detail="anchor_default 必须为大于 0 的有限数值")
    for k, v in data.anchors.items():
        if not _is_finite_num(v) or float(v) <= 0:
            raise HTTPException(status_code=400, detail=f"锚点值非法：{k} = {v!r}，必须为大于 0 的有限数值")

    def _mutate(cfg: dict):
        if "positives" not in cfg or not isinstance(cfg["positives"], dict):
            raise HTTPException(status_code=500, detail="scoring.yaml 缺少 positives 段")
        if "pb" not in cfg["positives"] or not isinstance(cfg["positives"]["pb"], dict):
            raise HTTPException(status_code=500, detail="scoring.yaml 缺少 positives.pb 段")
        cfg["positives"]["pb"]["anchor_default"] = float(data.anchor_default)
        cfg["positives"]["pb"]["anchors_by_industry"] = {str(k): float(v) for k, v in data.anchors.items()}

    new_hash = locked_scoring_yaml_update(_mutate, expected_hash=data.expected_hash)
    return {"status": "success", "message": "行业锚点 PB 已保存（原文件已备份为 .bak）", "config_hash": new_hash}


# ── 结构化打分配置读写（可视化表单，替代手改 YAML） ──

class ScoringTierItem(BaseModel):
    delta: StrictFiniteFloat
    score: StrictFiniteFloat


class ScoringBucketItem(BaseModel):
    max: StrictFiniteFloat
    score: StrictFiniteFloat


class ScoringWeightsModel(BaseModel):
    pb: StrictFiniteFloat
    pe_ttm: StrictFiniteFloat
    distance_from_1y_low: StrictFiniteFloat


class ScoringFactorConfigModel(BaseModel):
    anchor_default: StrictFiniteFloat
    tiers: List[ScoringTierItem]
    else_score: StrictFiniteFloat
    anchors_by_industry: Dict[str, StrictFiniteFloat]


class ScoringDistanceConfigModel(BaseModel):
    buckets: List[ScoringBucketItem]
    else_score: StrictFiniteFloat


class ScoringNegativesModel(BaseModel):
    treat_missing_as_pass: bool = True
    debt_ratio_condition: str = "below_industry_median"
    goodwill_max_pct: StrictFiniteFloat = 30.0
    pledge_max_pct: StrictFiniteFloat = 30.0


class ScoringExclusionsModel(BaseModel):
    exclude_if_st_in_name: bool = True
    min_price: StrictFiniteFloat = 0.0
    min_market_cap: StrictFiniteFloat = 0.0


class ScoringConfigUpdate(BaseModel):
    weights: ScoringWeightsModel
    min_total_score: StrictFiniteFloat
    pb: ScoringFactorConfigModel
    pe_ttm: ScoringFactorConfigModel
    distance_from_1y_low: ScoringDistanceConfigModel
    negatives: ScoringNegativesModel
    exclusions: ScoringExclusionsModel
    major_events_keywords: List[str]
    expected_hash: Optional[str] = None


def _split_tiers(raw_tiers: list, key_name: str):
    items = []
    else_score = 25.0
    for item in raw_tiers or []:
        if not isinstance(item, dict):
            continue
        if "else" in item:
            else_score = float(item["else"])
        elif key_name in item and "score" in item:
            items.append({key_name: float(item[key_name]), "score": float(item["score"])})
    return items, else_score


def _merge_tiers(items: list, key_name: str, else_score: float) -> list:
    out = []
    for item in items:
        val = getattr(item, key_name)
        score = item.score
        out.append({key_name: val, "score": score})
    out.append({"else": else_score})
    return out


def _assert_finite_range(
    val: float,
    name: str,
    lo: float = 0.0,
    hi: Optional[float] = None,
    *,
    strict_gt: Optional[float] = None,
):
    if not _is_finite_num(val):
        raise HTTPException(status_code=400, detail=f"{name} 必须为有限数值")
    if strict_gt is not None and float(val) <= strict_gt:
        raise HTTPException(status_code=400, detail=f"{name} 必须大于 {strict_gt}")
    if float(val) < lo:
        raise HTTPException(status_code=400, detail=f"{name} 不能小于 {lo}")
    if hi is not None and float(val) > hi:
        raise HTTPException(status_code=400, detail=f"{name} 不能大于 {hi}")


@router.get("/settings/scoring-config")
def get_scoring_config():
    """读取 scoring.yaml 的结构化业务配置及行业双锚点（PB / PE_TTM，复用统一锚点解析）"""
    yaml_path = os.path.join(PROJECT_ROOT, "config", "scoring.yaml")
    _raw_yaml_text, cfg, config_hash = _locked_read_valid_scoring_yaml(yaml_path)

    scoring_mod = _load_scoring_helper()
    l2_aliases = scoring_mod.get_config_l2_aliases(cfg)
    positives = cfg.get("positives") or {}
    weights = positives.get("weights") or {}
    pb_cfg = positives.get("pb") or {}
    pe_cfg = positives.get("pe_ttm") or {}
    dist_cfg = positives.get("distance_from_1y_low") or {}
    neg_cfg = cfg.get("negatives") or {}
    excl_cfg = cfg.get("exclusions") or {}
    major_cfg = cfg.get("major_events") or {}
    outputs_cfg = cfg.get("outputs") or {}

    pb_anchor_default = float(pb_cfg.get("anchor_default", 1.0))
    pb_ind_field = pb_cfg.get("industry_field_for_anchor", "anchor_industry")
    pb_anchors_raw = pb_cfg.get("anchors_by_industry") or {}
    pe_anchor_default = float(pe_cfg.get("anchor_default", 8.0))
    pe_ind_field = pe_cfg.get("industry_field_for_anchor", "anchor_industry")
    pe_anchors_raw = pe_cfg.get("anchors_by_industry") or {}

    pb_tiers, pb_else = _split_tiers(pb_cfg.get("tiers") or [], "delta")
    pe_tiers, pe_else = _split_tiers(pe_cfg.get("tiers") or [], "delta")
    dist_buckets, dist_else = _split_tiers(dist_cfg.get("buckets") or [], "max")

    # 行业层级与双锚点映射（复用统一锚点解析，返回命中键与回退来源）
    industry_warning = ""
    industries = []
    try:
        with get_db() as conn:
            count_row = conn.execute("SELECT COUNT(*) FROM stock_industry").fetchone()
            db_count = count_row[0] if count_row else 0
            if db_count == 0:
                industry_warning = "请先同步行业分类数据"
            else:
                rows = conn.execute(
                    "SELECT DISTINCT tdx_l1, tdx_l2, anchor_industry "
                    "FROM stock_industry "
                    "WHERE tdx_l1 != '' AND tdx_l2 != '' "
                    "ORDER BY tdx_l1, tdx_l2"
                ).fetchall()
                groups: dict = {}
                l1_order: list = []
                for row in rows:
                    l1 = row["tdx_l1"]
                    l2 = row["tdx_l2"]
                    ak = row["anchor_industry"] or l2
                    if l1 not in groups:
                        groups[l1] = []
                        l1_order.append(l1)
                    row_ctx = {"anchor_industry": ak, "tdx_l2": l2, "tdx_l1": l1}
                    pb_val, pb_key, pb_fb = scoring_mod.resolve_industry_anchor_detail(
                        row_ctx, pb_ind_field, pb_anchors_raw, l2_aliases, pb_anchor_default
                    )
                    pe_val, pe_key, pe_fb = scoring_mod.resolve_industry_anchor_detail(
                        row_ctx, pe_ind_field, pe_anchors_raw, l2_aliases, pe_anchor_default
                    )
                    pb_src = "explicit" if ak in pb_anchors_raw else ("fallback" if pb_key is not None else "default")
                    pe_src = "explicit" if ak in pe_anchors_raw else ("fallback" if pe_key is not None else "default")
                    groups[l1].append({
                        "l2": l2,
                        "anchor_key": ak,
                        "pb_anchor": float(pb_val),
                        "pb_source": pb_src,
                        "pb_matched_key": pb_key,
                        "pb_fallback_source": pb_fb,
                        "pe_anchor": float(pe_val),
                        "pe_source": pe_src,
                        "pe_matched_key": pe_key,
                        "pe_fallback_source": pe_fb,
                    })
                industries = [{"l1": l1, "children": groups[l1]} for l1 in l1_order]
    except Exception:
        industry_warning = "行业分类数据加载失败"

    raw_min_score = outputs_cfg.get("min_total_score")
    min_total_score_val = 70.0 if raw_min_score is None else float(raw_min_score)

    return {
        "status": "success",
        "data": {
            "weights": {
                "pb": float(weights.get("pb", 0.4)),
                "pe_ttm": float(weights.get("pe_ttm", 0.4)),
                "distance_from_1y_low": float(weights.get("distance_from_1y_low", 0.2)),
            },
            "min_total_score": min_total_score_val,
            "pb": {
                "anchor_default": pb_anchor_default,
                "tiers": pb_tiers,
                "else_score": pb_else,
                "anchors_by_industry": {str(k): float(v) for k, v in pb_anchors_raw.items()},
            },
            "pe_ttm": {
                "anchor_default": pe_anchor_default,
                "tiers": pe_tiers,
                "else_score": pe_else,
                "anchors_by_industry": {str(k): float(v) for k, v in pe_anchors_raw.items()},
            },
            "distance_from_1y_low": {
                "buckets": dist_buckets,
                "else_score": dist_else,
            },
            "negatives": {
                "treat_missing_as_pass": bool(neg_cfg.get("treat_missing_as_pass", True)),
                "debt_ratio_condition": str((neg_cfg.get("debt_ratio") or {}).get("condition") or "below_industry_median"),
                "goodwill_max_pct": float(
                    30
                    if (neg_cfg.get("goodwill_intangibles") or {}).get("max_pct") is None
                    else (neg_cfg.get("goodwill_intangibles") or {}).get("max_pct")
                ),
                "pledge_max_pct": float(
                    30
                    if (neg_cfg.get("controller_pledge") or {}).get("max_pct") is None
                    else (neg_cfg.get("controller_pledge") or {}).get("max_pct")
                ),
            },
            "exclusions": {
                "exclude_if_st_in_name": bool(excl_cfg.get("exclude_if_st_in_name", True)),
                "min_price": float(0 if excl_cfg.get("min_price") is None else excl_cfg.get("min_price")),
                "min_market_cap": float(0 if excl_cfg.get("min_market_cap") is None else excl_cfg.get("min_market_cap")),
            },
            "major_events_keywords": [str(k) for k in (major_cfg.get("keywords") or []) if str(k).strip()],
            "industries": industries,
            "industry_warning": industry_warning,
            "config_hash": config_hash,
        },
    }


@router.put("/settings/scoring-config")
def update_scoring_config(data: ScoringConfigUpdate):
    """结构化更新 scoring.yaml（保留 universe/l2_anchors/l2_aliases 等其余字段，先验后写 + 原子替换）"""
    import yaml
    import tempfile
    import shutil

    # 1. 业务范围校验
    _assert_finite_range(data.weights.pb, "PB 权重", 0.0, 1.0)
    _assert_finite_range(data.weights.pe_ttm, "PE 权重", 0.0, 1.0)
    _assert_finite_range(data.weights.distance_from_1y_low, "一年低点权重", 0.0, 1.0)
    weight_sum = data.weights.pb + data.weights.pe_ttm + data.weights.distance_from_1y_low
    if abs(weight_sum - 1.0) > 1e-3:
        raise HTTPException(
            status_code=400,
            detail=f"三项打分权重之和必须等于 100%（当前为 {weight_sum * 100:.1f}%）",
        )

    _assert_finite_range(data.min_total_score, "优选池最低总分", 0.0, 100.0)
    _assert_finite_range(data.pb.anchor_default, "PB 默认锚点", strict_gt=0.0)
    _assert_finite_range(data.pe_ttm.anchor_default, "PE 默认锚点", strict_gt=0.0)
    _assert_finite_range(data.pb.else_score, "PB 兜底得分", 0.0, 100.0)
    _assert_finite_range(data.pe_ttm.else_score, "PE 兜底得分", 0.0, 100.0)
    _assert_finite_range(data.distance_from_1y_low.else_score, "一年低点兜底得分", 0.0, 100.0)
    _assert_finite_range(data.negatives.goodwill_max_pct, "商誉+无形资产上限", 0.0, 100.0)
    _assert_finite_range(data.negatives.pledge_max_pct, "控股股东质押上限", 0.0, 100.0)
    _assert_finite_range(data.exclusions.min_price, "最低股价", 0.0)
    _assert_finite_range(data.exclusions.min_market_cap, "最低市值", 0.0)

    if data.negatives.debt_ratio_condition not in {"below_industry_median", "disabled"}:
        raise HTTPException(status_code=400, detail="资产负债率过滤条件非法")

    for label, tiers in (("PB 分档", data.pb.tiers), ("PE 分档", data.pe_ttm.tiers)):
        if not tiers:
            raise HTTPException(status_code=400, detail=f"{label}至少需要保留 1 档")
        for idx, t in enumerate(tiers):
            _assert_finite_range(t.delta, f"{label}第 {idx + 1} 档偏离阈值", 0.0)
            _assert_finite_range(t.score, f"{label}第 {idx + 1} 档得分", 0.0, 100.0)
            if idx > 0 and t.delta <= tiers[idx - 1].delta:
                raise HTTPException(status_code=400, detail=f"{label}的偏离阈值必须严格递增")

    if not data.distance_from_1y_low.buckets:
        raise HTTPException(status_code=400, detail="一年低点涨幅分桶至少需要保留 1 档")
    for idx, b in enumerate(data.distance_from_1y_low.buckets):
        _assert_finite_range(b.max, f"一年低点第 {idx + 1} 档涨幅上限", 0.0)
        _assert_finite_range(b.score, f"一年低点第 {idx + 1} 档得分", 0.0, 100.0)
        if idx > 0 and b.max <= data.distance_from_1y_low.buckets[idx - 1].max:
            raise HTTPException(status_code=400, detail="一年低点涨幅上限必须严格递增")

    for label, anchors in (("PB 行业锚点", data.pb.anchors_by_industry), ("PE 行业锚点", data.pe_ttm.anchors_by_industry)):
        for k, v in anchors.items():
            _assert_finite_range(v, f"{label} {k}", strict_gt=0.0)

    def _apply_mutation(cfg: dict):
        positives = cfg.setdefault("positives", {})
        positives["weights"] = {
            "pb": round(data.weights.pb, 4),
            "pe_ttm": round(data.weights.pe_ttm, 4),
            "distance_from_1y_low": round(data.weights.distance_from_1y_low, 4),
        }

        pb_cfg = positives.setdefault("pb", {})
        pb_cfg["anchor_default"] = round(data.pb.anchor_default, 4)
        pb_cfg["tiers"] = _merge_tiers(data.pb.tiers, "delta", data.pb.else_score)
        pb_cfg["anchors_by_industry"] = {
            k: round(v, 4) for k, v in data.pb.anchors_by_industry.items()
        }

        pe_cfg = positives.setdefault("pe_ttm", {})
        pe_cfg["anchor_default"] = round(data.pe_ttm.anchor_default, 4)
        pe_cfg["tiers"] = _merge_tiers(data.pe_ttm.tiers, "delta", data.pe_ttm.else_score)
        pe_cfg["anchors_by_industry"] = {
            k: round(v, 4) for k, v in data.pe_ttm.anchors_by_industry.items()
        }

        dist_cfg = positives.setdefault("distance_from_1y_low", {})
        dist_cfg["buckets"] = _merge_tiers(data.distance_from_1y_low.buckets, "max", data.distance_from_1y_low.else_score)

        neg_cfg = cfg.setdefault("negatives", {})
        neg_cfg["treat_missing_as_pass"] = bool(data.negatives.treat_missing_as_pass)
        neg_cfg.setdefault("debt_ratio", {})["condition"] = data.negatives.debt_ratio_condition
        neg_cfg.setdefault("goodwill_intangibles", {})["max_pct"] = round(data.negatives.goodwill_max_pct, 2)
        neg_cfg.setdefault("controller_pledge", {})["max_pct"] = round(data.negatives.pledge_max_pct, 2)

        excl_cfg = cfg.setdefault("exclusions", {})
        excl_cfg["exclude_if_st_in_name"] = bool(data.exclusions.exclude_if_st_in_name)
        excl_cfg["min_price"] = round(data.exclusions.min_price, 4)
        excl_cfg["min_market_cap"] = round(data.exclusions.min_market_cap, 4)

        cleaned_keywords = []
        seen_kw = set()
        for kw in data.major_events_keywords:
            s = str(kw or "").strip()
            if s and s not in seen_kw:
                seen_kw.add(s)
                cleaned_keywords.append(s)
        cfg.setdefault("major_events", {})["keywords"] = cleaned_keywords
        cfg.setdefault("outputs", {})["min_total_score"] = round(data.min_total_score, 2)

    new_hash = locked_scoring_yaml_update(_apply_mutation, expected_hash=data.expected_hash)
    return {
        "status": "success",
        "message": "评分与风控策略已保存（原文件已备份为 .bak）",
        "config_hash": new_hash,
    }


# ── 上交所港股通汇率状态与手动同步 ──

@router.get("/settings/fx-rates/status")
def get_fx_rates_status():
    """获取上交所港股通结算/参考汇率同步状态"""
    from web.backend.services.fx_rates import get_hk_fx_status

    return {"status": "success", "data": get_hk_fx_status()}


@router.post("/settings/fx-rates/sync")
def sync_fx_rates():
    """手动从上交所拉取最新港股通结算汇兑比率与参考汇率"""
    from web.backend.services.fx_rates import sync_sse_hk_fx_rates

    try:
        data = sync_sse_hk_fx_rates()
        return {"status": "success", "message": f"已同步 {data.get('synced_rows', 0)} 个交易日港股通汇率", "data": data}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"同步上交所港股通汇率失败: {e}")


@router.get("/settings/{key}")
def get_setting(key: str):
    """Get a single setting by key"""
    with get_db() as conn:
        c = conn.cursor()
        c.execute('SELECT value, description FROM system_settings WHERE key = ?', (key,))
        row = c.fetchone()

    if not row:
        raise HTTPException(status_code=404, detail=f"Setting '{key}' not found")

    return {
        "status": "success",
        "key": key,
        **_serialize_setting(key, row["value"], row["description"]),
    }

PROTECTED_SETTING_KEYS = frozenset({"scheduler_config", "scheduler_last_run"})


@router.put("/settings/{key}")
def update_setting(key: str, data: SettingUpdate):
    """Update a single setting"""
    if key in PROTECTED_SETTING_KEYS:
        raise HTTPException(status_code=403, detail=f"系统保护配置 '{key}' 请通过专用严格鉴权运维接口修改")
    updated_at = sh_timestamp_str()
    with get_db() as conn:
        c = conn.cursor()
        c.execute('''
            UPDATE system_settings
            SET value = ?, updated_at = ?
            WHERE key = ?
        ''', (data.value, updated_at, key))

        if c.rowcount == 0:
            c.execute('''
                INSERT INTO system_settings (key, value, updated_at)
                VALUES (?, ?, ?)
            ''', (key, data.value, updated_at))

        conn.commit()

    return {"status": "success", "message": f"Setting '{key}' updated"}

def _validate_batch_settings(settings_map: Dict[str, str]):
    """对策略与汇率类系统参数执行基础范围校验。"""
    def _parse_float(key: str) -> Optional[float]:
        if key not in settings_map:
            return None
        try:
            val = float(settings_map[key])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"参数 {key} 必须为数值")
        if not math.isfinite(val):
            raise HTTPException(status_code=400, detail=f"参数 {key} 必须为有限数值")
        return val

    pb_bottom = _parse_float("pb_bottom")
    pb_average = _parse_float("pb_average")
    max_position = _parse_float("max_position")
    hkd_cny_rate = _parse_float("hkd_cny_rate")

    if pb_bottom is not None and pb_bottom <= 0:
        raise HTTPException(status_code=400, detail="PB 底部必须大于 0")
    if pb_average is not None and pb_average <= 0:
        raise HTTPException(status_code=400, detail="市场平均 PB 必须大于 0")
    if pb_bottom is not None and pb_average is not None and pb_bottom >= pb_average:
        raise HTTPException(status_code=400, detail="PB 底部必须小于市场平均 PB")
    if max_position is not None and not (0.0 < max_position <= 1.0):
        raise HTTPException(status_code=400, detail="最大仓位比例必须在 (0, 1] 范围内")
    if hkd_cny_rate is not None and not (0.5 < hkd_cny_rate < 2.0):
        raise HTTPException(status_code=400, detail="港币兑人民币参考汇率必须在 0.5 到 2.0 之间")
    if "llm_base_url" in settings_map:
        raw_url = str(settings_map["llm_base_url"] or "").strip()
        if raw_url:
            import urllib.parse as _urlparse
            parsed = _urlparse.urlparse(raw_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise HTTPException(status_code=400, detail="AI 接口地址格式无效，仅支持 http:// 或 https://")
    if "llm_api_key" in settings_map:
        raw_key = str(settings_map["llm_api_key"] or "")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_key):
            raise HTTPException(status_code=400, detail="AI API Key 不能包含换行或控制字符")


@router.put("/settings")
def update_settings_batch(data: SettingsBatch):
    """Update multiple settings at once"""
    blocked_keys = sorted(k for k in data.settings.keys() if k in PROTECTED_SETTING_KEYS)
    if blocked_keys:
        raise HTTPException(
            status_code=403,
            detail=f"系统保护配置 {blocked_keys} 请通过专用严格鉴权运维接口修改",
        )
    _validate_batch_settings(data.settings)
    updated_at = sh_timestamp_str()
    with get_db() as conn:
        c = conn.cursor()
        updated = 0
        for key, value in data.settings.items():
            c.execute('''
                UPDATE system_settings
                SET value = ?, updated_at = ?
                WHERE key = ?
            ''', (value, updated_at, key))

            if c.rowcount == 0:
                c.execute('''
                    INSERT INTO system_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                ''', (key, value, updated_at))

            updated += 1

        conn.commit()

    return {"status": "success", "message": f"Updated {updated} settings"}

# --- Helper functions for other modules ---

def _open_settings_db_ro():
    from web.backend import database as db_mod
    if get_db is _DEFAULT_GET_DB and db_mod.get_db is _DEFAULT_GET_DB:
        return get_db_readonly()
    return get_db() if get_db is not _DEFAULT_GET_DB else db_mod.get_db()


def get_setting_value(key: str, default: str = None) -> str:
    """Get a setting value strictly read-only (for internal use by market/inspector modules)."""
    with _open_settings_db_ro() as conn:
        if conn is None:
            return default
        c = conn.cursor()
        c.execute('SELECT value FROM system_settings WHERE key = ?', (key,))
        row = c.fetchone()

    if row:
        return row["value"]
    return default

def get_pb_settings() -> dict:
    """Get PB-related settings for position calculation"""
    return {
        "pb_bottom": float(get_setting_value("pb_bottom", "1.0")),
        "pb_average": float(get_setting_value("pb_average", "2.5")),
        "max_position": float(get_setting_value("max_position", "0.95"))
    }
