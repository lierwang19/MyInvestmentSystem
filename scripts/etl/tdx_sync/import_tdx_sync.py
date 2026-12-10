#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
import_tdx_sync.py — 工作站端：解包 tar.gz 并调用现有 ETL 函数入库
====================================================================
运行位置：工作站（<WORKSTATION_IP>），项目根目录
前置：export_tdx_day.py 已在本机 TDX 上打好 tar.gz，并传输到工作站某目录。

流程：
  1. 解包 tar.gz 到临时目录（保持 vipdoc/sh|sz/lday/xxx.day 结构）
  2. 复用 scripts/etl/import_tdx_day_to_db.py 的解析+入库函数
     （parse_tdx_day_file / upsert_daily_price / connect_db / init_db）
  3. 按 stock_industry_base.csv 中的 ts_code 逐票入库（幂等，重复跑会 UPDATE）

用法：
    # 全量导入（解包整个 tar.gz，覆盖所有市场）
    python scripts/etl/tdx_sync/import_tdx_sync.py \
        --tar /path/to/tdx_day_20261026.tar.gz \
        --db data/market.db

    # 只导入指定代码（配合 export 端 --only-codes）
    python scripts/etl/tdx_sync/import_tdx_sync.py \
        --tar /path/to/tdx_day.tar.gz \
        --codes 000001.SZ,600000.SH

    # 解包后保留临时目录（调试用）
    python ... --keep-extract

依赖：pandas（项目已有）
"""

from __future__ import annotations

import argparse
import gzip
import os
import re
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

import pandas as pd

# ── 项目根目录定位 ──
# 脚本位于 <project>/scripts/etl/tdx_sync/import_tdx_sync.py
# 需要向上 3 级：tdx_sync → etl → scripts → 项目根
_THIS = Path(__file__).resolve()
_PROJECT_ROOT = _THIS.parent.parent.parent.parent

# ── 复用现有 ETL 的函数 ──
# 将 scripts/etl 加入 sys.path，使 import 能找到 import_tdx_day_to_db
sys.path.insert(0, str(_THIS.parent.parent))  # scripts/etl/

from import_tdx_day_to_db import (  # noqa: E402
    connect_db,
    init_db,
    parse_tdx_day_file,
    upsert_daily_price,
)

# ── DB 路径（与现有脚本一致的兜底逻辑）──
def _default_db_path() -> str:
    try:
        from web.backend.config import resolve_db_path
        return resolve_db_path("market.db")
    except ImportError:
        new = str(_PROJECT_ROOT / "data" / "market.db")
        old = str(_PROJECT_ROOT / "market.db")
        if os.path.exists(new) or not os.path.exists(old):
            os.makedirs(str(_PROJECT_ROOT / "data"), exist_ok=True)
            return new
        return old


DEFAULT_BASE = str(_PROJECT_ROOT / "stock_industry_base.csv")


# =========================================================
# 安全解包与成员校验
# =========================================================

MAX_ARCHIVE_MEMBERS = 20050
MAX_ARCHIVE_FILES = 20000
MAX_SINGLE_FILE_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
MAX_ARCHIVE_STREAM_BYTES = MAX_ARCHIVE_TOTAL_BYTES + 64 * 1024 * 1024
MAX_PAX_HEADER_BYTES = 4096
MAX_TOTAL_EXT_HEADER_BYTES = 256 * 1024
_ALLOWED_DIR_RE = re.compile(r"^vipdoc(?:/(?:sh|sz|bj)(?:/lday)?)?$")
_ALLOWED_DAY_FILE_RE = re.compile(r"^vipdoc/(sh|sz|bj)/lday/[A-Za-z0-9._-]+\.day$")


class _LimitedStream:
    """Wrap decompressed gzip stream beneath tarfile parser to hard-cap total bytes AND pre-validate raw 512B tar headers."""

    def __init__(self, stream, max_bytes: int):
        self._stream = stream
        self._max_bytes = max_bytes
        self.bytes_read = 0
        self._raw_headers = 0
        self._ext_bytes = 0
        self._state = "header"
        self._header_buf = bytearray()
        self._skip_remaining = 0

    def _inspect_raw_bytes(self, data: bytes) -> None:
        mv = memoryview(data)
        pos = 0
        n = len(mv)
        while pos < n:
            if self._state == "skip":
                take = min(self._skip_remaining, n - pos)
                self._skip_remaining -= take
                pos += take
                if self._skip_remaining == 0:
                    self._state = "header"
                continue
            need = 512 - len(self._header_buf)
            take = min(need, n - pos)
            self._header_buf.extend(mv[pos : pos + take])
            pos += take
            if len(self._header_buf) < 512:
                break
            hdr = bytes(self._header_buf)
            self._header_buf.clear()
            if hdr == b"\x00" * 512:
                continue
            self._raw_headers += 1
            if self._raw_headers > MAX_ARCHIVE_MEMBERS:
                raise ValueError(f"归档原始成员头总数超限: > {MAX_ARCHIVE_MEMBERS}")
            typeflag = hdr[156:157]
            size_field = hdr[124:136]
            if size_field[0:1] == b"\x80":
                declared_size = int.from_bytes(size_field[1:], "big")
            else:
                oct_str = size_field.rstrip(b"\x00 ").decode("ascii", errors="ignore").strip()
                declared_size = int(oct_str, 8) if oct_str else 0
            # 严格白名单原始 tar 头类型：仅允许普通文件(0/\0)、目录(5)、标准 PAX 扩展头(x/g)；
            # 直接在解析器之下拒绝 SOLARIS_XHDTYPE(X)、GNU 长名(L/K) 及所有链接/设备类型
            if typeflag in (b"x", b"g"):
                if declared_size > MAX_PAX_HEADER_BYTES:
                    raise ValueError(f"归档原始扩展头超限: {declared_size} bytes")
                self._ext_bytes += declared_size
                if self._ext_bytes > MAX_TOTAL_EXT_HEADER_BYTES:
                    raise ValueError(f"归档累计扩展元数据超限: {self._ext_bytes} bytes")
            elif typeflag not in (b"0", b"\x00", b"5"):
                raise ValueError(f"归档包含禁止的原始成员头类型: {typeflag!r}")
            padded = ((declared_size + 511) // 512) * 512
            if padded > 0:
                self._skip_remaining = padded
                self._state = "skip"

    def read(self, size: int = -1) -> bytes:
        chunk = self._stream.read(size)
        if chunk:
            self.bytes_read += len(chunk)
            if self.bytes_read > self._max_bytes:
                raise ValueError(f"归档解压字节流超限: > {self._max_bytes} bytes")
            self._inspect_raw_bytes(chunk)
        return chunk

    def close(self) -> None:
        self._stream.close()


def _open_limited_tar(tar_path: Path):
    """Open tar.gz in streaming mode over a byte-capped gzip stream (shared by dry-run and extract)."""
    from contextlib import contextmanager

    @contextmanager
    def _ctx():
        gz = gzip.open(tar_path, "rb")
        limited = _LimitedStream(gz, MAX_ARCHIVE_STREAM_BYTES)
        try:
            with tarfile.open(fileobj=limited, mode="r|") as tar:
                yield tar
        finally:
            limited.close()

    return _ctx()


def _normalize_member_relpath(raw_name: str) -> str:
    if not isinstance(raw_name, str) or not raw_name or "\x00" in raw_name or "\\" in raw_name:
        raise ValueError(f"非法归档成员名: {raw_name!r}")
    if raw_name.startswith("/"):
        raise ValueError(f"归档成员禁止绝对路径: {raw_name}")
    posix = PurePosixPath(raw_name)
    parts = [p for p in posix.parts if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"归档成员包含越界路径: {raw_name}")
    return "/".join(parts)


def iter_validated_tar_files(tar: tarfile.TarFile):
    """
    流式逐成员校验 tar.gz（绝不调用 getmembers() 一次性加载全表）：
    - 所有成员（目录+文件）均纳入 MAX_ARCHIVE_MEMBERS 计数并尽早阻断
    - 限制单成员 PAX 扩展头体积，防止扩展元数据滥用
    - 拒绝 symlink / hardlink / 设备文件 / FIFO / 重复目录 / 重复文件
    - 仅允许 vipdoc/(sh|sz|bj)/lday/*.day 白名单路径与大小上限
    逐个 yield (TarInfo, normalized_relpath)（仅普通文件）。
    """
    seen_files: set[str] = set()
    seen_dirs: set[str] = set()
    total_members = 0
    file_count = 0
    total_bytes = 0

    while True:
        member = tar.next()
        if member is None:
            break
        total_members += 1
        if total_members > MAX_ARCHIVE_MEMBERS:
            raise ValueError(f"归档成员总数超限: > {MAX_ARCHIVE_MEMBERS}")

        if getattr(member, "pax_headers", None):
            pax_size = sum(len(str(k).encode("utf-8")) + len(str(v).encode("utf-8")) for k, v in member.pax_headers.items())
            if pax_size > MAX_PAX_HEADER_BYTES:
                raise ValueError(f"归档扩展元数据超限: {member.name} ({pax_size} bytes)")

        if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo() or member.isdev():
            raise ValueError(f"归档包含禁止的特殊成员或链接: {member.name}")

        rel = _normalize_member_relpath(member.name)
        if member.isdir():
            if not _ALLOWED_DIR_RE.fullmatch(rel):
                raise ValueError(f"归档包含白名单外目录: {member.name}")
            if rel in seen_dirs:
                raise ValueError(f"归档包含重复目录路径: {rel}")
            seen_dirs.add(rel)
            continue
        if not member.isfile():
            raise ValueError(f"归档包含不支持的成员类型: {member.name}")
        if not _ALLOWED_DAY_FILE_RE.fullmatch(rel):
            raise ValueError(f"归档包含白名单外文件: {member.name}")
        if rel in seen_files:
            raise ValueError(f"归档包含重复文件路径: {rel}")
        if member.size < 0 or member.size > MAX_SINGLE_FILE_BYTES:
            raise ValueError(f"归档单文件体积超限: {rel} ({member.size} bytes)")
        file_count += 1
        if file_count > MAX_ARCHIVE_FILES:
            raise ValueError(f"归档文件数量超限: > {MAX_ARCHIVE_FILES}")
        total_bytes += member.size
        if total_bytes > MAX_ARCHIVE_TOTAL_BYTES:
            raise ValueError(f"归档总解压体积超限: {total_bytes} bytes")

        seen_files.add(rel)
        yield member, rel


def validate_tar_members(tar: tarfile.TarFile) -> list[tuple[tarfile.TarInfo, str]]:
    """兼容封装：流式校验全部成员并返回通过校验的文件列表。"""
    return list(iter_validated_tar_files(tar))


def list_validated_day_codes(tar_path: Path) -> set[str]:
    """在不解压落盘的前提下通过受限解压流校验归档并提取所含 ts_code 集合（供 --dry-run 使用）。"""
    codes: set[str] = set()
    with _open_limited_tar(tar_path) as tar:
        for _member, rel in iter_validated_tar_files(tar):
            parts = rel.split("/")
            market = parts[1].lower()
            stem = Path(parts[3]).stem
            if stem.lower().startswith(market) and len(stem) > len(market):
                code6 = stem[len(market):]
                codes.add(f"{code6}.{market.upper()}")
    return codes


def extract_tar_gz(tar_path: Path, dest_dir: Path) -> int:
    """
    安全解包 tar.gz 到 dest_dir，仅流式写出通过白名单校验的 .day 普通文件。
    返回解出的文件数。
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    total_written = 0
    extracted = 0

    with _open_limited_tar(tar_path) as tar:
        for member, rel in iter_validated_tar_files(tar):
            target = (dest_resolved / rel).resolve()
            if dest_resolved not in target.parents:
                raise ValueError(f"非法目标路径: {member.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tar.extractfile(member)
            if src is None:
                raise ValueError(f"无法读取归档文件内容: {rel}")
            file_written = 0
            with src, open(target, "wb") as dst:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    file_written += len(chunk)
                    total_written += len(chunk)
                    if file_written > MAX_SINGLE_FILE_BYTES:
                        raise ValueError(f"解压流单文件体积超限: {rel}")
                    if total_written > MAX_ARCHIVE_TOTAL_BYTES:
                        raise ValueError("解压流总体积超限")
                    dst.write(chunk)
            extracted += 1
    return extracted


def _has_day_file(tmp_dir: Path, ts_code: str) -> bool:
    """检查解包目录中是否存在该 ts_code 对应的 .day 文件。"""
    if not isinstance(ts_code, str) or "." not in ts_code:
        return False
    code6, exch = ts_code.split(".")
    exch = exch.lower()
    market = exch if exch in ("sh", "sz", "bj") else None
    if market is None:
        return False
    day_path = tmp_dir / "vipdoc" / market / "lday" / f"{market}{code6}.day"
    return day_path.exists()


# =========================================================
# 主流程
# =========================================================

def main():
    ap = argparse.ArgumentParser(
        description="解包 TDX .day tar.gz 并导入 market.db（复用现有 ETL 函数）"
    )
    ap.add_argument(
        "--tar",
        required=True,
        help="export_tdx_day.py 生成的 tar.gz 路径",
    )
    ap.add_argument(
        "--db",
        required=True,
        help="目标 SQLite 暂存库路径（禁止指向正式 data/market.db）",
    )
    ap.add_argument(
        "--base",
        default=DEFAULT_BASE,
        help="stock_industry_base.csv 路径（需含 ts_code 列）",
    )
    ap.add_argument(
        "--codes",
        default=None,
        help="只导入指定 ts_code，逗号分隔（默认全部）",
    )
    ap.add_argument(
        "--skip-bj",
        type=int,
        default=1,
        help="是否跳过 .BJ 北交所标的，1=跳过（默认）",
    )
    ap.add_argument(
        "--keep-extract",
        action="store_true",
        help="解包后保留临时目录（调试用，默认自动清理）",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="只列出将导入的文件，不实际写入 DB",
    )

    args = ap.parse_args()

    tar_path = Path(args.tar).expanduser().resolve()
    if not tar_path.exists():
        raise SystemExit(f"tar.gz 不存在: {tar_path}")

    db_path = Path(args.db).expanduser().resolve()
    base_csv = Path(args.base).expanduser().resolve()
    if not base_csv.exists():
        raise SystemExit(f"基础清单不存在: {base_csv}")

    # ── 读取基础表 ──
    base = pd.read_csv(base_csv, dtype={"ts_code": str})
    if "ts_code" not in base.columns:
        raise SystemExit("基础表缺少 ts_code 列")
    base = base.drop_duplicates("ts_code").copy()
    if args.skip_bj:
        base = base[~base["ts_code"].str.endswith(".BJ")].reset_index(drop=True)
    if args.codes:
        wanted = set(c.strip() for c in args.codes.split(",") if c.strip())
        base = base[base["ts_code"].isin(wanted)].reset_index(drop=True)

    print(f"标的数量：{len(base)}")

    if args.dry_run:
        # dry-run 不解包落盘，仅校验归档结构并统计有/无对应文件的数量
        available_codes = list_validated_day_codes(tar_path)
        with_file = sum(1 for ts in base["ts_code"] if ts in available_codes)
        print(f"[dry-run] 归档校验通过：共 {len(base)} 只，其中 {with_file} 只有对应 .day 文件，{len(base)-with_file} 只无对应文件")
        print("[dry-run] 不解包、不写入数据库。如需详细列表，去掉 --dry-run 后看 stdout。")
        return

    # ── 解包到临时目录 ──
    tmp_dir = Path(tempfile.mkdtemp(prefix="tdx_sync_"))
    try:
        n_files = extract_tar_gz(tar_path, tmp_dir)
        print(f"解包完成：{n_files} 个文件 → {tmp_dir}")

        # ── 入库 ──
        imported = 0
        missing = []
        empty = []

        # 正式模式：构建 ts_code → .day 文件路径 的映射
        code_map: dict[str, Path] = {}
        for market in ("sh", "sz", "bj"):
            lday = tmp_dir / "vipdoc" / market / "lday"
            if not lday.is_dir():
                continue
            for f in lday.glob("*.day"):
                code6 = f.stem[2:]
                ts = f"{code6}.{market.upper()}"
                code_map[ts] = f

        conn = connect_db(str(db_path))
        init_db(conn)

        for i, row in base.iterrows():
            ts = row["ts_code"]
            day_file = code_map.get(ts)
            if day_file is None or not day_file.exists():
                missing.append({"ts_code": ts, "reason": "无对应 .day 文件"})
                continue

            df_hist = parse_tdx_day_file(day_file)
            if df_hist.empty:
                empty.append({"ts_code": ts, "file": str(day_file)})
                continue

            upsert_daily_price(conn, ts, df_hist)
            imported += 1

            if (i + 1) % 500 == 0 or (i + 1) == len(base):
                print(f"[{i+1}/{len(base)}] 已导入 {imported} 只，当前：{ts}")

        conn.close()

        # ── 汇总 ──
        print("\n=== 导入完成 ===")
        print(f"成功导入：{imported} 只")
        if missing:
            print(f"缺少 .day 文件：{len(missing)} 只")
            if len(missing) <= 20:
                for m in missing:
                    print(f"  {m['ts_code']}")
            else:
                for m in missing[:10]:
                    print(f"  {m['ts_code']}")
                print(f"  ... 共 {len(missing)} 只")
        if empty:
            print(f".day 为空/解析失败：{len(empty)} 只")

    finally:
        if not args.keep_extract:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            print(f"\n已清理临时目录: {tmp_dir}")
        else:
            print(f"\n保留解包目录（调试）: {tmp_dir}")


if __name__ == "__main__":
    main()
