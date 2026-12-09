# -*- coding: utf-8 -*-
from fastapi import APIRouter, UploadFile, File, HTTPException
from web.backend import file_lock as fcntl
import io
import json
import os
import re
import shutil
import sys
import tempfile
import uuid
import pandas as pd

router = APIRouter()

from web.backend.config import PROJECT_ROOT
from web.backend.time_utils import sh_compact_timestamp, sh_timestamp_str
from web.backend.upload_security import (
    MAX_GENERIC_UPLOAD_BYTES,
    ensure_within_root,
    open_verified_dir_fd,
    read_limited_upload,
    validate_storage_component,
)

UPLOAD_DIR = os.path.join(PROJECT_ROOT, "data", "uploads")
ICON_DIR = os.path.join(PROJECT_ROOT, "data")
os.makedirs(UPLOAD_DIR, exist_ok=True)

# NOTE: Specific routes MUST be declared before generic {file_type} route
@router.post("/upload/incon")
async def upload_incon(file: UploadFile = File(...)):
    """Upload incon.dat file for TDX industry classification"""
    import hashlib
    from pathlib import Path
    from scripts.etl.windows_industry_pull import (
        atomic_write_bytes,
        atomic_write_json,
        parse_incon_tdxrshy,
        read_optional_json,
    )

    filename = file.filename or ""
    if not filename.endswith('.dat'):
        raise HTTPException(status_code=400, detail="Only .dat files are allowed")

    save_path = Path(ICON_DIR) / "incon.dat"
    try:
        file_bytes = await read_limited_upload(file, MAX_GENERIC_UPLOAD_BYTES)
        l1r, l2r, l3r = parse_incon_tdxrshy(file_bytes)
        if not l1r:
            raise HTTPException(
                status_code=400,
                detail="incon.dat 未包含有效 #TDXRSHY 段，已拒绝覆盖现有行业映射文件",
            )
        atomic_write_bytes(save_path, file_bytes)
        meta_path = Path(ICON_DIR) / "incon_meta.json"
        meta = read_optional_json(meta_path)
        meta.update({
            "source": "manual_upload",
            "updated_at": sh_timestamp_str(),
            "incon": {
                "size_bytes": len(file_bytes),
                "sha256": hashlib.sha256(file_bytes).hexdigest(),
                "rshy_counts": {"l1": len(l1r), "l2": len(l2r or {}), "l3": len(l3r or {})},
            },
        })
        atomic_write_json(meta_path, meta)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save incon.dat: {str(e)}")

    return {
        "status": "success",
        "filename": "incon.dat",
        "path": str(save_path),
    }

@router.post("/upload/{file_type}")
async def upload_file(file_type: str, file: UploadFile = File(...), account_id: str = None):
    """
    Upload Excel files.
    file_type: 'industry', 'market', 'holdings'
    account_id: required only for 'holdings'
    """
    valid_types = ["industry", "market", "holdings"]
    if file_type not in valid_types:
        raise HTTPException(status_code=400, detail=f"Invalid file type. Must be one of {valid_types}")

    filename = file.filename or ""
    if not filename.endswith(('.xlsx', '.xls', '.csv')):
        raise HTTPException(status_code=400, detail="Only Excel/CSV files are allowed")

    # Generate unique filename with timestamp + uuid suffix to prevent concurrent overwrites
    timestamp = sh_compact_timestamp()
    ext = os.path.splitext(filename)[1].lower()
    save_name = f"{file_type}_{timestamp}_{uuid.uuid4().hex[:8]}{ext}"
    tmp_name = f".{file_type}_tmp_{uuid.uuid4().hex[:12]}{ext}"

    # Open a verified directory fd anchored at UPLOAD_DIR on POSIX (rejects symlinked root/components).
    # On Windows, directory fds / dir_fd= kwargs are unsupported; verify containment & symlinks via ensure_within_root.
    use_dir_fd = sys.platform != "win32"
    dir_fd = None
    if file_type == "holdings":
        if not account_id:
            raise HTTPException(status_code=400, detail="account_id is required for uploading holdings")
        account_id = validate_storage_component(account_id, "account_id")
        if use_dir_fd:
            dir_fd = open_verified_dir_fd(UPLOAD_DIR, ("holdings", account_id), create=True)
            target_dir = ensure_within_root(UPLOAD_DIR, os.path.join(UPLOAD_DIR, "holdings", account_id))
        else:
            ensure_within_root(UPLOAD_DIR, UPLOAD_DIR)
            os.makedirs(UPLOAD_DIR, exist_ok=True)
            holdings_dir = ensure_within_root(UPLOAD_DIR, os.path.join(UPLOAD_DIR, "holdings"))
            os.makedirs(holdings_dir, exist_ok=True)
            target_dir = ensure_within_root(UPLOAD_DIR, os.path.join(holdings_dir, account_id))
            os.makedirs(target_dir, exist_ok=True)
        save_path = ensure_within_root(UPLOAD_DIR, os.path.join(target_dir, save_name))
    else:
        if use_dir_fd:
            dir_fd = open_verified_dir_fd(UPLOAD_DIR, (), create=True)
            target_dir = ensure_within_root(UPLOAD_DIR, UPLOAD_DIR)
        else:
            ensure_within_root(UPLOAD_DIR, UPLOAD_DIR)
            os.makedirs(UPLOAD_DIR, exist_ok=True)
            target_dir = ensure_within_root(UPLOAD_DIR, UPLOAD_DIR)
        save_path = ensure_within_root(UPLOAD_DIR, os.path.join(target_dir, save_name))

    # Read upload bytes first, then stage via O_CREAT|O_EXCL|O_NOFOLLOW
    try:
        file_bytes = await read_limited_upload(file, MAX_GENERIC_UPLOAD_BYTES)
    except HTTPException:
        if dir_fd is not None:
            os.close(dir_fd)
        raise
    except Exception as e:
        if dir_fd is not None:
            os.close(dir_fd)
        raise HTTPException(status_code=500, detail=f"Failed to read uploaded file: {str(e)}")

    tmp_created = False
    tmp_path = ensure_within_root(UPLOAD_DIR, os.path.join(target_dir, tmp_name))

    def _replace_in_target(src_name: str, dst_name: str) -> None:
        if dir_fd is not None:
            os.replace(src_name, dst_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            src_p = ensure_within_root(UPLOAD_DIR, os.path.join(target_dir, src_name))
            dst_p = ensure_within_root(UPLOAD_DIR, os.path.join(target_dir, dst_name))
            os.replace(src_p, dst_p)

    def _unlink_in_target(name: str) -> None:
        if dir_fd is not None:
            os.unlink(name, dir_fd=dir_fd)
        else:
            os.unlink(ensure_within_root(UPLOAD_DIR, os.path.join(target_dir, name)))

    try:
        create_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        if dir_fd is not None:
            fd = os.open(tmp_name, create_flags, 0o600, dir_fd=dir_fd)
        else:
            fd = os.open(tmp_path, create_flags, 0o600)
        tmp_created = True
        try:
            with os.fdopen(fd, "wb") as buffer:
                buffer.write(file_bytes)
                buffer.flush()
                os.fsync(buffer.fileno())
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

        # Validate/parse directly from the in-memory bytes written to the temp file (zero path TOCTOU)
        try:
            if ext == ".csv":
                df = pd.read_csv(io.BytesIO(file_bytes), nrows=5)
            else:
                df = pd.read_excel(io.BytesIO(file_bytes), nrows=5)
            columns = df.columns.tolist()
        except Exception as e:
            return {
                "status": "warning",
                "message": f"File parsing failed, corrupted file has been removed (not saved): {str(e)}",
            }

        # Holdings uploads:
        # 1) Full row validation on the exact same in-memory bytes BEFORE acquiring lock
        # 2) Keep staged file hidden (.holdings_tmp_...) until SQLite commits holdings + metadata atomically
        # 3) Only after DB commit succeeds, atomically reveal the archive
        if file_type == "holdings" and account_id:
            try:
                parsed_rows = _parse_and_validate_holdings_bytes(file_bytes, ext)
            except Exception as e:
                logger.warning(f"Warning: Holdings validation failed: {e}")
                return {
                    "status": "warning",
                    "message": f"持仓导入失败，原持仓未改动：{e}",
                    "migrated_to_db": 0,
                }

            holdings_fd = open_verified_dir_fd(UPLOAD_DIR, ("holdings",), create=True) if use_dir_fd else None
            lock_fd = None
            archive_published = False
            try:
                lock_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
                if holdings_fd is not None:
                    lock_fd = os.open(f".{account_id}.lock", lock_flags, 0o600, dir_fd=holdings_fd)
                else:
                    lock_path = ensure_within_root(UPLOAD_DIR, os.path.join(UPLOAD_DIR, "holdings", f".{account_id}.lock"))
                    lock_fd = os.open(lock_path, lock_flags, 0o600)
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                try:
                    # 1) 先可靠落盘不可变归档并 fsync 账户目录与父目录，确保崩溃后目录项不丢失
                    _replace_in_target(tmp_name, save_name)
                    tmp_created = False
                    archive_published = True
                    if dir_fd is not None and holdings_fd is not None:
                        try:
                            os.fsync(dir_fd)
                            os.fsync(holdings_fd)
                        except OSError:
                            pass
                    # 2) 再以 SQLite 同事务提交 holdings + holdings_latest_import 作为唯一可见性提交点
                    migrated_count = _commit_holdings_rows_to_db(
                        account_id,
                        parsed_rows,
                        archive_meta={
                            "latest_file": save_name,
                            "upload_time": timestamp,
                            "path": save_path,
                        },
                    )
                    # 3) 在账户锁内清理残留的未引用临时文件
                    try:
                        for entry in os.listdir(target_dir):
                            if entry.startswith(".holdings_tmp_") and entry != tmp_name:
                                try:
                                    _unlink_in_target(entry)
                                except OSError:
                                    pass
                    except OSError:
                        pass
                except Exception:
                    if archive_published:
                        try:
                            _unlink_in_target(save_name)
                            if dir_fd is not None:
                                os.fsync(dir_fd)
                        except OSError:
                            pass
                    raise
                finally:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except Exception as e:
                logger.warning(f"Warning: Holdings migration failed: {e}")
                return {
                    "status": "warning",
                    "message": f"持仓导入失败，原持仓未改动：{e}",
                    "migrated_to_db": 0,
                }
            finally:
                if lock_fd is not None:
                    os.close(lock_fd)
                if holdings_fd is not None:
                    os.close(holdings_fd)

            return {
                "status": "success",
                "filename": save_name,
                "path": save_path,
                "preview_columns": columns,
                "rows_preview": len(df),
                "migrated_to_db": migrated_count,
            }

        _replace_in_target(tmp_name, save_name)
        tmp_created = False
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save file: {str(e)}")
    finally:
        if tmp_created:
            try:
                _unlink_in_target(tmp_name)
            except OSError:
                pass
        if dir_fd is not None:
            os.close(dir_fd)

    return {
        "status": "success",
        "filename": save_name,
        "path": save_path,
        "preview_columns": columns,
        "rows_preview": len(df),
        "migrated_to_db": 0
    }

from web.backend.utils import normalize_code
import logging

logger = logging.getLogger(__name__)

def _parse_and_validate_holdings_df(df: pd.DataFrame) -> list[tuple[str, str, int, float]]:
    cols = df.columns

    def find_col(keywords):
        for k in keywords:
            for c in cols:
                if k in c:
                    return c
        return None

    code_col = find_col(["证券代码", "代码", "Code", "ts_code"])
    name_col = find_col(["证券名称", "名称", "Name"])
    qty_col = find_col(["证券数量", "数量", "股份余额", "Quantity", "Amount"])
    cost_col = find_col(["成本价", "Cost"])

    if not code_col or not qty_col:
        raise ValueError(f"Cannot find required columns. Available: {cols.tolist()}")

    import math
    valid_ts_code_re = re.compile(r"^(?:\d{6}\.(?:SH|SZ|BJ|NQ)|\d{5}\.HK)$")

    parsed = []
    errors = []
    for idx, row in df.iterrows():
        try:
            raw_code = row[code_col]
            if raw_code is None or (isinstance(raw_code, float) and pd.isna(raw_code)) or not str(raw_code).strip():
                raise ValueError("证券代码为空")
            ts_code = normalize_code(raw_code)
            if not valid_ts_code_re.fullmatch(ts_code):
                raise ValueError(f"证券代码格式无效: {raw_code!r} -> {ts_code!r}")
            name = row[name_col] if name_col else ""
            if name is None or (isinstance(name, float) and pd.isna(name)):
                name = ""
            quantity_f = float(row[qty_col]) if pd.notna(row[qty_col]) else 0.0
            cost = float(row[cost_col]) if cost_col and pd.notna(row.get(cost_col)) else 0.0
            if not math.isfinite(quantity_f) or not math.isfinite(cost):
                raise ValueError("数量或成本价不是有限数值")
            quantity = int(quantity_f)
            if quantity <= 0:
                continue
            if any(p[0] == ts_code for p in parsed):
                raise ValueError(f"证券代码 {ts_code} 重复")
            parsed.append((ts_code, name, quantity, cost))
        except Exception as e:
            errors.append(f"第 {idx + 2} 行: {e}")

    if errors:
        raise ValueError(f"持仓文件有 {len(errors)} 行无法解析，未做任何修改：" + "；".join(errors[:5]))
    if not parsed:
        raise ValueError("持仓文件未解析出任何有效正数量持仓，已拒绝覆盖现有持仓")
    return parsed


def _parse_and_validate_holdings_bytes(file_bytes: bytes, ext: str) -> list[tuple[str, str, int, float]]:
    if ext == ".csv":
        df = pd.read_csv(io.BytesIO(file_bytes), dtype=str)
    else:
        df = pd.read_excel(io.BytesIO(file_bytes), dtype=str)
    return _parse_and_validate_holdings_df(df)


def _parse_and_validate_holdings_file(file_path: str) -> list[tuple[str, str, int, float]]:
    """Read and validate all rows of a holdings CSV/Excel file without touching the DB."""
    if file_path.endswith(".csv"):
        df = pd.read_csv(file_path, dtype=str)
    else:
        df = pd.read_excel(file_path, dtype=str)
    return _parse_and_validate_holdings_df(df)


def _commit_holdings_rows_to_db(
    account_id: str,
    parsed: list[tuple[str, str, int, float]],
    *,
    archive_meta: dict | None = None,
) -> int:
    """Atomically replace an account's holdings AND record committed import metadata in one transaction."""
    from web.backend.database import get_db

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        c = conn.cursor()
        if not c.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone():
            raise ValueError(f"账户 {account_id} 不存在，请先创建账户再导入持仓")
        now_ts = sh_timestamp_str()
        old_buy_pb = {r["ts_code"]: r["buy_pb"] for r in c.execute(
            "SELECT ts_code, buy_pb FROM holdings WHERE account_id = ?", (account_id,)
        ).fetchall() if r["buy_pb"]}
        c.execute('DELETE FROM holdings WHERE account_id = ?', (account_id,))
        for ts_code, name, quantity, cost in parsed:
            c.execute('''
                INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (account_id, ts_code, name, quantity, round(cost, 4), round(quantity * cost, 2),
                  old_buy_pb.get(ts_code, 0.0), now_ts, now_ts))
        migrated = len(parsed)
        if archive_meta is not None:
            # 强制建表并同事务持久化导入记录，杜绝旧库缺表导致静默跳过
            c.execute("CREATE TABLE IF NOT EXISTS system_settings (key TEXT PRIMARY KEY, value TEXT)")
            rec = {
                **archive_meta,
                "committed_at": now_ts,
                "migrated_count": migrated,
            }
            c.execute(
                """
                INSERT INTO system_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (f"holdings_latest_import:{account_id}", json.dumps(rec, ensure_ascii=False)),
            )
        conn.commit()
    logger.info(f"✅ Migrated {migrated} holdings to database for account {account_id}")
    return migrated


def _write_holdings_commit_marker(acc_dir: str, filename: str, save_path: str, migrated_count: int) -> None:
    marker_path = os.path.join(acc_dir, ".latest_committed.json")
    payload = {
        "latest_file": filename,
        "upload_time": filename.split("_")[1] if "_" in filename else "Unknown",
        "path": save_path,
        "committed_at": sh_timestamp_str(),
        "migrated_count": migrated_count,
    }
    fd, tmp_marker = tempfile.mkstemp(prefix=".marker_", suffix=".tmp", dir=acc_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as mf:
            json.dump(payload, mf, ensure_ascii=False)
            mf.flush()
            os.fsync(mf.fileno())
        os.replace(tmp_marker, marker_path)
    finally:
        if os.path.exists(tmp_marker):
            try:
                os.unlink(tmp_marker)
            except OSError:
                pass


def migrate_holdings_to_db(file_path: str, account_id: str) -> int:
    """Migrate holdings from Excel/CSV file to database"""
    parsed = _parse_and_validate_holdings_file(file_path)
    lock_dir = os.path.join(UPLOAD_DIR, "holdings")
    os.makedirs(lock_dir, exist_ok=True)
    lock_path = ensure_within_root(UPLOAD_DIR, os.path.join(lock_dir, f".{account_id}.lock"))
    with open(lock_path, "a", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            return _commit_holdings_rows_to_db(account_id, parsed)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


@router.get("/files/status")
def get_files_status():
    """List most recent files for each type"""
    files = os.listdir(UPLOAD_DIR)
    status = {}
    
    for ft in ["industry", "market", "holdings"]:
        # Filter files starting with file_type
        relevant = [f for f in files if f.startswith(ft)]
        relevant.sort(reverse=True) # Descending, so latest timestamp first
        
        if relevant:
            latest = relevant[0]
            status[ft] = {
                "latest_file": latest,
                "upload_time": latest.split("_")[1] if "_" in latest else "Unknown",
                "path": os.path.join(UPLOAD_DIR, latest)
            }
        else:
            status[ft] = None

    # incon.dat status
    incon_path = os.path.join(ICON_DIR, "incon.dat")
    if os.path.exists(incon_path):
        mtime = os.path.getmtime(incon_path)
        from datetime import datetime as dt
        from web.backend.time_utils import SH_TZ
        status["incon_dat"] = {
            "exists": True,
            "time": dt.fromtimestamp(mtime, tz=SH_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "size": os.path.getsize(incon_path)
        }
    else:
        status["incon_dat"] = None

    return status

_LEGACY_HOLDINGS_NAME_RE = re.compile(r"^holdings_\d{8}_\d{6}\.(?:csv|xlsx|xls)$")


@router.get("/files/status/holdings/{account_id}")
def get_holdings_status(account_id: str):
    """Get holdings status for specific account (authoritative committed DB record; never returns uncommitted files)."""
    from web.backend.database import get_db_readonly

    account_id = validate_storage_component(account_id, "account_id")
    acc_dir = ensure_within_root(UPLOAD_DIR, os.path.join(UPLOAD_DIR, "holdings", account_id))

    with get_db_readonly() as conn:
        if conn is not None:
            has_settings = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='system_settings'"
            ).fetchone()
            if has_settings:
                row = conn.execute(
                    "SELECT value FROM system_settings WHERE key = ?",
                    (f"holdings_latest_import:{account_id}",),
                ).fetchone()
                if row and row[0]:
                    rec = json.loads(row[0])
                    latest_file = rec.get("latest_file")
                    if not isinstance(latest_file, str) or not latest_file or latest_file.startswith("."):
                        raise HTTPException(status_code=500, detail="已提交持仓导入记录格式异常")
                    verified_path = ensure_within_root(UPLOAD_DIR, os.path.join(acc_dir, latest_file))
                    if not os.path.isfile(verified_path):
                        raise HTTPException(status_code=500, detail=f"已提交持仓归档文件缺失: {latest_file}")
                    return {
                        "latest_file": latest_file,
                        "upload_time": rec.get("upload_time") or (latest_file.split("_")[1] if "_" in latest_file else "Unknown"),
                        "path": verified_path,
                        "committed_at": rec.get("committed_at"),
                        "migrated_count": rec.get("migrated_count"),
                    }

    # 无 DB 提交记录时，仅兼容旧格式历史归档（不带 8 位随机后缀），绝不把新格式未提交文件当作已生效持仓
    if not os.path.isdir(acc_dir):
        return None
    legacy_files = [f for f in os.listdir(acc_dir) if _LEGACY_HOLDINGS_NAME_RE.fullmatch(f)]
    legacy_files.sort(reverse=True)
    if legacy_files:
        latest = legacy_files[0]
        return {
            "latest_file": latest,
            "upload_time": latest.split("_")[1] if "_" in latest else "Unknown",
            "path": ensure_within_root(UPLOAD_DIR, os.path.join(acc_dir, latest)),
        }
    return None
