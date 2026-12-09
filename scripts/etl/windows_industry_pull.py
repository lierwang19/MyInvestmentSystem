# -*- coding: utf-8 -*-
"""Pure-stdlib Windows TDX industry file puller and market alignment checker.

Runs safely on both the Linux host (/usr/bin/python3, no pandas/fastapi)
and inside the invest_backend container.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import closing
import csv
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

SH_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_WINDOWS_HOST = "windows"
DEFAULT_WINDOWS_CLIENT_DIR = r"D:\Stocks\TDX"
MIN_VALID_TDXHY_ROWS = 4000
_SAFE_SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _allowed_windows_hosts() -> set[str]:
    raw = os.environ.get("TDX_WINDOWS_ALLOWED_HOSTS", "").strip()
    allowed = {h.strip() for h in raw.split(",") if h.strip()} if raw else {DEFAULT_WINDOWS_HOST}
    env_host = os.environ.get("TDX_WINDOWS_HOST", "").strip()
    if env_host:
        allowed.add(env_host)
    return allowed


def _validate_windows_host(host: str) -> str:
    candidate = str(host or "").strip()
    if not candidate or candidate.startswith("-") or not _SAFE_SSH_HOST_RE.fullmatch(candidate):
        raise ValueError(f"非法的 Windows SSH 主机名: {host!r}")
    allowed = _allowed_windows_hosts()
    if candidate not in allowed:
        raise ValueError(f"Windows SSH 主机名 {candidate!r} 不在宿主机允许白名单 {sorted(allowed)} 中")
    return candidate


def _sh_timestamp_str() -> str:
    return datetime.now(SH_TZ).strftime("%Y-%m-%d %H:%M:%S")


def atomic_write_bytes(path: Path, data: bytes) -> None:
    import sys as _sys, time as _time
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_bytes(data)
        for _attempt in range(6 if _sys.platform == "win32" else 1):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if _sys.platform != "win32" or _attempt >= 5:
                    raise
                _time.sleep(0.02 * (_attempt + 1))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def atomic_write_json(path: Path, payload: Any) -> None:
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    atomic_write_bytes(path, raw)


def read_optional_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load_windows_pull_config(project_root: str | Path) -> Dict[str, str]:
    """仅从宿主机环境变量或预置默认值读取 SSH 目标，不信任容器可写挂载的 config/industry_sync.json。"""
    host = os.environ.get("TDX_WINDOWS_HOST") or DEFAULT_WINDOWS_HOST
    client_dir = os.environ.get("TDX_WINDOWS_DIR") or DEFAULT_WINDOWS_CLIENT_DIR
    return {
        "windows_host": _validate_windows_host(str(host).strip() or DEFAULT_WINDOWS_HOST),
        "client_dir": str(client_dir).strip() or DEFAULT_WINDOWS_CLIENT_DIR,
    }


def parse_incon_tdxrshy(
    data: bytes,
) -> Tuple[Optional[Dict[str, str]], Optional[Dict[str, str]], Optional[Dict[str, str]]]:
    """Parse the #TDXRSHY (X-prefix) section from incon.dat bytes."""
    try:
        text = data.decode("gbk", errors="ignore")
    except Exception:
        return None, None, None

    lines = text.replace("\r\n", "\n").split("\n")
    start_idx = None
    end_idx = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == "#TDXRSHY":
            start_idx = i + 1
        elif start_idx is not None and stripped.startswith("######"):
            end_idx = i
            break

    if start_idx is None:
        return None, None, None
    if end_idx is None:
        end_idx = len(lines)

    l1: Dict[str, str] = {}
    l2: Dict[str, str] = {}
    l3: Dict[str, str] = {}

    for i in range(start_idx, end_idx):
        line = lines[i].strip()
        if not line or not line.startswith("X"):
            continue
        parts = line.split("|", 1)
        if len(parts) != 2:
            continue
        code = parts[0].strip()
        name = parts[1].strip()
        code_digits = code[1:]
        if len(code_digits) == 2:
            l1[code] = name
        elif len(code_digits) == 4:
            l2[code] = name
        elif len(code_digits) == 6:
            l3[code] = name

    if not l1:
        return None, None, None
    return l1, l2, l3


def parse_tdxhy_bytes(data: bytes) -> List[Dict[str, Any]]:
    """Parse tdxhy.cfg bytes into [{market, code, tdx_code}, ...]."""
    try:
        text = data.decode("gbk", errors="ignore")
    except Exception:
        return []

    records: List[Dict[str, Any]] = []
    for raw_line in text.replace("\r\n", "\n").split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("|")
        if len(parts) < 6:
            continue
        market_raw = parts[0].strip()
        code_raw = parts[1].strip()
        if not market_raw.isdigit() or not code_raw:
            continue
        records.append({
            "market": int(market_raw),
            "code": code_raw.zfill(6),
            "tdx_code": parts[5].strip(),
        })
    return records


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _build_windows_read_script(client_dir: str) -> str:
    dir_q = _ps_quote(client_dir)
    return (
        "$ProgressPreference='SilentlyContinue'\n"
        "$ErrorActionPreference='Stop'\n"
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8\n"
        f"$base={dir_q}\n"
        "$readFile={\n"
        "  param([string]$path)\n"
        "  if(-not (Test-Path -LiteralPath $path -PathType Leaf)){ return $null }\n"
        "  $item=Get-Item -LiteralPath $path\n"
        "  $fs=[System.IO.FileStream]::new($path,[System.IO.FileMode]::Open,[System.IO.FileAccess]::Read,[System.IO.FileShare]::ReadWrite)\n"
        "  try{\n"
        "    $ms=New-Object System.IO.MemoryStream\n"
        "    try{\n"
        "      $fs.CopyTo($ms)\n"
        "      $bytes=$ms.ToArray()\n"
        "    }finally{ $ms.Dispose() }\n"
        "  }finally{ $fs.Dispose() }\n"
        "  $sha=[System.Security.Cryptography.SHA256]::Create()\n"
        "  try{ $hash=([System.BitConverter]::ToString($sha.ComputeHash($bytes))).Replace('-','').ToLowerInvariant() }\n"
        "  finally{ $sha.Dispose() }\n"
        "  return [pscustomobject]@{\n"
        "    path=$item.FullName\n"
        "    length=$bytes.Length\n"
        "    mtime=$item.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss')\n"
        "    sha256=$hash\n"
        "    b64=[System.Convert]::ToBase64String($bytes)\n"
        "  }\n"
        "}\n"
        "$inconPath=Join-Path $base 'incon.dat'\n"
        "$hyPath=Join-Path $base 'T0002\\hq_cache\\tdxhy.cfg'\n"
        "$res=[pscustomobject]@{\n"
        "  incon=(& $readFile $inconPath)\n"
        "  tdxhy_cfg=(& $readFile $hyPath)\n"
        "}\n"
        "$res | ConvertTo-Json -Compress -Depth 4\n"
    )


def _run_windows_powershell(host: str, script: str, timeout: int = 25) -> str:
    safe_host = _validate_windows_host(host)
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "--",
        safe_host,
        "powershell -NoProfile -EncodedCommand " + encoded,
    ]
    try:
        import sys as _sys
        win_kw = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if _sys.platform == "win32" else {}
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **win_kw,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"连接 Windows 主机 ({host}) 超时（>{timeout}s），请确认主机在线且 SSH 可达"
        ) from exc
    except OSError as exc:
        raise RuntimeError(
            f"调用 ssh 连接 Windows 主机 ({host}) 失败：{exc}"
        ) from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
        raise RuntimeError(
            f"连接 Windows 主机 ({host}) 失败，请确认主机在线且 SSH 可达：{detail[-400:]}"
        )
    return proc.stdout


def _decode_and_verify_remote_file(entry: Any, label: str) -> Tuple[bytes, Dict[str, Any]]:
    if not isinstance(entry, dict) or not entry.get("b64"):
        raise ValueError(f"Windows 端未返回有效的 {label} 内容")
    raw = base64.b64decode(entry["b64"])
    actual_sha = hashlib.sha256(raw).hexdigest().lower()
    expected_sha = str(entry.get("sha256") or "").strip().lower()
    if expected_sha and actual_sha != expected_sha:
        raise ValueError(f"{label} 传输 SHA256 校验失败: {actual_sha} != {expected_sha}")
    return raw, {
        "remote_path": str(entry.get("path") or ""),
        "remote_mtime": str(entry.get("mtime") or ""),
        "size_bytes": len(raw),
        "sha256": actual_sha,
    }


def _find_case_insensitive_file(base: Path, *parts: str) -> Optional[Path]:
    """Resolve a nested path case-insensitively under base, rejecting any symlink escape."""
    base_resolved = base.resolve()
    cur = base_resolved
    for part in parts:
        if not cur.is_dir() or cur.is_symlink():
            return None
        direct = cur / part
        if direct.exists() and not direct.is_symlink():
            cur = direct
        else:
            target = part.lower()
            match = next(
                (child for child in cur.iterdir() if child.name.lower() == target and not child.is_symlink()),
                None,
            )
            if match is None:
                return None
            cur = match
        resolved = cur.resolve()
        if not resolved.is_relative_to(base_resolved):
            return None
    if cur.is_symlink() or not cur.is_file():
        return None
    return cur


def _read_regular_file_nofollow(path: Path) -> Tuple[bytes, os.stat_result]:
    """Read a regular non-symlink file safely using O_NOFOLLOW (and O_BINARY on Windows)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not os.path.isfile(path) or path.is_symlink():
            raise ValueError(f"拒绝读取非普通文件或符号链接: {path}")
        with os.fdopen(fd, "rb") as fp:
            fd = -1
            return fp.read(), st
    finally:
        if fd >= 0:
            os.close(fd)


def _pull_from_local_mount(root: Path, mount_dir: Path) -> Dict[str, Any]:
    """Read incon.dat and T0002/hq_cache/tdxhy.cfg directly from a read-only mounted local TDX directory."""
    incon_src = _find_case_insensitive_file(mount_dir, "incon.dat")
    if incon_src is None:
        raise FileNotFoundError(
            f"未在挂载目录 {mount_dir} 中找到 incon.dat。"
            "请在 .env 中设置 TDX_CLIENT_DIR=你的通达信安装目录（如 D:/new_tdx）并执行 docker compose up -d 重启容器，"
            "或直接在页面手动上传 incon.dat。"
        )

    incon_bytes, incon_stat = _read_regular_file_nofollow(incon_src)
    l1, l2, l3 = parse_incon_tdxrshy(incon_bytes)
    if not l1:
        raise ValueError("读取的 incon.dat 未包含有效 #TDXRSHY 段，已拒绝覆盖现有字典")

    incon_info: Dict[str, Any] = {
        "remote_path": str(incon_src),
        "remote_mtime": datetime.fromtimestamp(incon_stat.st_mtime, tz=SH_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "size_bytes": len(incon_bytes),
        "sha256": hashlib.sha256(incon_bytes).hexdigest().lower(),
        "rshy_counts": {
            "l1": len(l1),
            "l2": len(l2 or {}),
            "l3": len(l3 or {}),
        },
    }

    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(data_dir / "incon.dat", incon_bytes)

    tdxhy_info: Optional[Dict[str, Any]] = None
    tdxhy_warning: Optional[str] = None
    try:
        hy_src = _find_case_insensitive_file(mount_dir, "T0002", "hq_cache", "tdxhy.cfg")
        if hy_src is not None:
            hy_bytes, hy_stat = _read_regular_file_nofollow(hy_src)
            hy_rows = parse_tdxhy_bytes(hy_bytes)
            if len(hy_rows) < MIN_VALID_TDXHY_ROWS:
                tdxhy_warning = (
                    f"本地通达信 tdxhy.cfg 有效记录仅 {len(hy_rows)} 条（低于 {MIN_VALID_TDXHY_ROWS}），"
                    "已保留现有本地 tdxhy.cfg"
                )
            else:
                atomic_write_bytes(data_dir / "tdxhy.cfg", hy_bytes)
                tdxhy_info = {
                    "remote_path": str(hy_src),
                    "remote_mtime": datetime.fromtimestamp(hy_stat.st_mtime, tz=SH_TZ).strftime("%Y-%m-%d %H:%M:%S"),
                    "size_bytes": len(hy_bytes),
                    "sha256": hashlib.sha256(hy_bytes).hexdigest().lower(),
                    "row_count": len(hy_rows),
                }
        else:
            tdxhy_warning = "本地通达信目录未找到 T0002/hq_cache/tdxhy.cfg，仅更新了 incon.dat"
    except Exception as exc:
        tdxhy_warning = f"tdxhy.cfg 读取或校验失败，已保留现有本地缓存：{exc}"

    now_str = _sh_timestamp_str()
    meta_path = data_dir / "incon_meta.json"
    existing_meta = read_optional_json(meta_path)
    meta: Dict[str, Any] = {
        "source": "local_mount",
        "windows_host": "local",
        "client_dir": str(mount_dir),
        "updated_at": now_str,
        "incon": incon_info,
        "tdxhy_cfg": tdxhy_info if tdxhy_info is not None else existing_meta.get("tdxhy_cfg"),
    }
    if tdxhy_warning:
        meta["tdxhy_warning"] = tdxhy_warning
    atomic_write_json(meta_path, meta)

    return {
        "status": "success",
        "source": "local_mount",
        "windows_host": "local",
        "client_dir": str(mount_dir),
        "updated_at": now_str,
        "incon": incon_info,
        "tdxhy_cfg": tdxhy_info,
        "tdxhy_warning": tdxhy_warning,
    }


def _read_configured_local_client_dir(root: Path) -> str:
    """Read user-configured local TDX directory from data/user_data.db system_settings."""
    user_db = root / "data" / "user_data.db"
    if not user_db.is_file():
        return ""
    try:
        with closing(sqlite3.connect(user_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
            row = conn.execute(
                "SELECT value FROM system_settings WHERE key = 'tdx_local_client_dir'"
            ).fetchone()
            if row and row[0]:
                return str(row[0]).strip()
    except Exception:
        return ""
    return ""


def pull_from_windows(
    project_root: str | Path,
    *,
    windows_host: Optional[str] = None,
    client_dir: Optional[str] = None,
    timeout: int = 25,
) -> Dict[str, Any]:
    """Pull incon.dat and T0002\\hq_cache\\tdxhy.cfg from local directory (Desktop/Docker) or Windows via SSH."""
    root = Path(project_root)
    mount_env = os.environ.get("TDX_LOCAL_CLIENT_MOUNT", "").strip()
    in_container = os.environ.get("DATA_CENTER_IN_CONTAINER", "").strip().lower() in ("1", "true", "yes", "on")
    desktop_mode = os.environ.get("MIS_DESKTOP_MODE", "").strip().lower() in ("1", "true", "yes", "on")

    if not windows_host:
        configured_dir = _read_configured_local_client_dir(root)
        if configured_dir and not in_container:
            return _pull_from_local_mount(root, Path(configured_dir))
        if desktop_mode and not configured_dir:
            raise FileNotFoundError(
                "尚未设置通达信安装目录。请在「行业分类」页面点击「设置通达信目录」填写本机通达信目录（如 D:\\new_tdx）后再拉取。"
            )
        if mount_env:
            mount_path = Path(mount_env)
            if _find_case_insensitive_file(mount_path, "incon.dat") is not None or in_container:
                return _pull_from_local_mount(root, mount_path)

    cfg = load_windows_pull_config(root)
    host = (windows_host or cfg["windows_host"]).strip()
    cdir = (client_dir or cfg["client_dir"]).strip()

    stdout = _run_windows_powershell(host, _build_windows_read_script(cdir), timeout=timeout)
    raw_text = stdout.strip()
    if not raw_text:
        raise RuntimeError(f"Windows 主机 ({host}) 未返回文件内容")
    # PowerShell output might contain leading BOM or blank lines; parse the last JSON line.
    json_line = raw_text.splitlines()[-1].lstrip("\ufeff").strip()
    try:
        payload = json.loads(json_line)
    except ValueError as exc:
        raise RuntimeError(f"解析 Windows 返回 JSON 失败：{json_line[:200]}") from exc

    if not payload.get("incon"):
        raise FileNotFoundError(f"Windows 客户端目录未找到 incon.dat：{cdir}\\incon.dat")

    incon_bytes, incon_info = _decode_and_verify_remote_file(payload["incon"], "incon.dat")
    l1, l2, l3 = parse_incon_tdxrshy(incon_bytes)
    if not l1:
        raise ValueError("拉取的 incon.dat 未包含有效 #TDXRSHY 段，已拒绝覆盖现有字典")

    incon_info["rshy_counts"] = {
        "l1": len(l1),
        "l2": len(l2 or {}),
        "l3": len(l3 or {}),
    }

    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    incon_dest = data_dir / "incon.dat"
    atomic_write_bytes(incon_dest, incon_bytes)

    tdxhy_info: Optional[Dict[str, Any]] = None
    tdxhy_warning: Optional[str] = None
    if payload.get("tdxhy_cfg"):
        try:
            hy_bytes, hy_meta = _decode_and_verify_remote_file(payload["tdxhy_cfg"], "tdxhy.cfg")
            hy_rows = parse_tdxhy_bytes(hy_bytes)
            if len(hy_rows) < MIN_VALID_TDXHY_ROWS:
                tdxhy_warning = (
                    f"Windows tdxhy.cfg 有效记录仅 {len(hy_rows)} 条（低于 {MIN_VALID_TDXHY_ROWS}），"
                    "已保留现有本地 tdxhy.cfg"
                )
            else:
                atomic_write_bytes(data_dir / "tdxhy.cfg", hy_bytes)
                hy_meta["row_count"] = len(hy_rows)
                tdxhy_info = hy_meta
        except Exception as exc:
            tdxhy_warning = f"tdxhy.cfg 校验失败，已保留现有本地缓存：{exc}"
    else:
        tdxhy_warning = f"Windows 端未找到 {cdir}\\T0002\\hq_cache\\tdxhy.cfg，仅更新了 incon.dat"

    now_str = _sh_timestamp_str()
    meta_path = data_dir / "incon_meta.json"
    existing_meta = read_optional_json(meta_path)
    meta: Dict[str, Any] = {
        "source": "windows_auto",
        "windows_host": host,
        "client_dir": cdir,
        "updated_at": now_str,
        "incon": incon_info,
        "tdxhy_cfg": tdxhy_info if tdxhy_info is not None else existing_meta.get("tdxhy_cfg"),
    }
    if tdxhy_warning:
        meta["tdxhy_warning"] = tdxhy_warning
    atomic_write_json(meta_path, meta)

    return {
        "status": "success",
        "source": "windows_auto",
        "windows_host": host,
        "client_dir": cdir,
        "updated_at": now_str,
        "incon": incon_info,
        "tdxhy_cfg": tdxhy_info,
        "tdxhy_warning": tdxhy_warning,
    }


def _load_industry_roster(root: Path) -> Tuple[Dict[str, str], str]:
    """Read current HS A-share industry roster {ts_code: name} and max synced_at."""
    ind_map: Dict[str, str] = {}
    synced_at = ""

    user_db = root / "data" / "user_data.db"
    if user_db.is_file():
        try:
            with closing(
                sqlite3.connect(user_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
            ) as conn:
                has_tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stock_industry'"
                ).fetchone()
                if has_tbl:
                    for code, name, ts in conn.execute(
                        "SELECT ts_code, name, synced_at FROM stock_industry "
                        "WHERE ts_code LIKE '%.SH' OR ts_code LIKE '%.SZ'"
                    ):
                        if code:
                            ind_map[str(code)] = str(name or "")
                        if ts and str(ts) > synced_at:
                            synced_at = str(ts)
        except sqlite3.Error:
            pass

    if not ind_map:
        csv_path = root / "stock_industry_base.csv"
        if csv_path.is_file():
            try:
                with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
                    for row in csv.DictReader(f):
                        code = (row.get("ts_code") or "").strip()
                        if code.endswith((".SH", ".SZ")):
                            ind_map[code] = (row.get("name") or "").strip()
            except OSError:
                pass

    return ind_map, synced_at


def _codes_with_price_history(conn: sqlite3.Connection, codes: List[str]) -> set[str]:
    """Bounded IN query against market_raw_daily and daily_price (never full-table scan)."""
    if not codes:
        return set()
    found: set[str] = set()
    has_raw = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_raw_daily'"
        ).fetchone()
    )
    has_dp = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_price'"
        ).fetchone()
    )
    batch_size = 400
    for i in range(0, len(codes), batch_size):
        batch = codes[i : i + batch_size]
        placeholders = ",".join("?" for _ in batch)
        if has_raw:
            for (c,) in conn.execute(
                f"SELECT DISTINCT ts_code FROM market_raw_daily WHERE ts_code IN ({placeholders})",
                batch,
            ):
                found.add(str(c))
        remaining = [c for c in batch if c not in found]
        if has_dp and remaining:
            rp = ",".join("?" for _ in remaining)
            for (c,) in conn.execute(
                f"SELECT DISTINCT ts_code FROM daily_price WHERE ts_code IN ({rp})",
                remaining,
            ):
                found.add(str(c))
    return found


def compute_industry_market_alignment(project_root: str | Path) -> Dict[str, Any]:
    """Compare stock_industry against latest market.db active HS A-share roster."""
    root = Path(project_root)
    ind_map, synced_at = _load_industry_roster(root)
    market_db = root / "data" / "market.db"
    if not market_db.is_file():
        return {
            "available": False,
            "reason": "market.db 不存在",
            "synced_at": synced_at,
            "industry_count": len(ind_map),
        }

    hs_cond = "(ts_code LIKE '%.SH' OR ts_code LIKE '%.SZ')"
    try:
        with closing(
            sqlite3.connect(market_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        ) as conn:
            conn.execute("PRAGMA query_only=ON")
            has_raw = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_raw_daily'"
                ).fetchone()
            )
            if not has_raw:
                return {
                    "available": False,
                    "reason": "market_raw_daily 表不存在",
                    "synced_at": synced_at,
                    "industry_count": len(ind_map),
                }
            row = conn.execute(
                f"SELECT MAX(trade_date) FROM market_raw_daily WHERE {hs_cond}"
            ).fetchone()
            latest_date = str(row[0]) if row and row[0] else ""
            if not latest_date:
                return {
                    "available": False,
                    "reason": "market_raw_daily 暂无行情数据",
                    "synced_at": synced_at,
                    "industry_count": len(ind_map),
                }

            traded_codes = {
                str(r[0])
                for r in conn.execute(
                    f"SELECT ts_code FROM market_raw_daily WHERE trade_date=? AND {hs_cond}",
                    (latest_date,),
                )
                if r[0]
            }
            daily_records: Dict[str, Dict[str, Any]] = {}
            has_records = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'"
                ).fetchone()
            )
            if has_records:
                source_key = latest_date.replace("-", "")
                for ts_code, payload_text in conn.execute(
                    f"SELECT ts_code, payload FROM records WHERE source='daily' AND source_key=? AND {hs_cond}",
                    (source_key,),
                ):
                    if not ts_code:
                        continue
                    try:
                        parsed = json.loads(payload_text) if payload_text else {}
                        daily_records[str(ts_code)] = parsed if isinstance(parsed, dict) else {}
                    except ValueError:
                        daily_records[str(ts_code)] = {}

            active_codes = traded_codes | set(daily_records.keys())
            ind_codes = set(ind_map.keys())
            missing_new_codes = sorted(active_codes - ind_codes)
            extra_ind_codes = sorted(ind_codes - active_codes)

            has_history = _codes_with_price_history(conn, extra_ind_codes)
            stale_delisted_codes = [c for c in extra_ind_codes if c in has_history]
            pending_ipo_codes = [c for c in extra_ind_codes if c not in has_history]

    except sqlite3.Error as exc:
        return {
            "available": False,
            "reason": f"读取 market.db 失败: {exc}",
            "synced_at": synced_at,
            "industry_count": len(ind_map),
        }

    aligned = (len(missing_new_codes) == 0) and (len(stale_delisted_codes) == 0)
    return {
        "available": True,
        "latest_trade_date": latest_date,
        "synced_at": synced_at,
        "industry_count": len(ind_codes),
        "market_active_count": len(active_codes),
        "data_center_union_count": len(ind_codes | active_codes),
        "aligned": aligned,
        "missing_new_count": len(missing_new_codes),
        "missing_new_samples": [
            {
                "ts_code": c,
                "name": str((daily_records.get(c) or {}).get("name") or ""),
            }
            for c in missing_new_codes[:30]
        ],
        "stale_delisted_count": len(stale_delisted_codes),
        "stale_delisted_samples": [
            {"ts_code": c, "name": ind_map.get(c, "")}
            for c in stale_delisted_codes[:30]
        ],
        "pending_ipo_count": len(pending_ipo_codes),
        "pending_ipo_samples": [
            {"ts_code": c, "name": ind_map.get(c, "")}
            for c in pending_ipo_codes[:20]
        ],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Windows 行业文件拉取与市场全集对齐检查")
    ap.add_argument("--root", default=".", help="项目根目录")
    ap.add_argument("--pull", action="store_true", help="从 Windows 主机拉取 incon.dat 与 tdxhy.cfg")
    ap.add_argument("--check-alignment", action="store_true", help="检查行业库与市场在市全集对齐情况")
    args = ap.parse_args()

    root = Path(args.root).resolve()
    out: Dict[str, Any] = {}
    if args.pull:
        out["pull"] = pull_from_windows(root)
    if args.check_alignment or not args.pull:
        out["alignment"] = compute_industry_market_alignment(root)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
