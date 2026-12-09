#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
export_tdx_day.py — TDX 机器端：将本地 .day 文件打包为 tar.gz
====================================================================
运行位置：装有 TDX（平安证券客户端）的 Windows 机器
目标：将 vipdoc/{sh,sz,bj}/lday 下指定日期（或全部）的 .day 文件
      打包为 tar.gz，供工作站端 import_tdx_sync.py 接收并入库。

用法：
    # 全量：打包所有 .day 文件（首次/全量同步用）
    python export_tdx_day.py --tdx-root "D:/Stocks/平安证券" --full --out tdx_day_20261026.tar.gz

    # 增量：只打包最近 N 个自然日的文件（按文件 mtime 筛选）
    python export_tdx_day.py --tdx-root "D:/Stocks/平安证券" --recent-days 2 --out tdx_day.tar.gz

    # 指定市场（默认 sh,sz；北交所需手动加 bj）
    python export_tdx_day.py --tdx-root "D:/Stocks/平安证券" --markets sh,sz,bj --out tdx_day.tar.gz

    # 只打包指定股票
    python export_tdx_day.py --tdx-root "D:/Stocks/平安证券" --only-codes 000001.SZ,600000.SH --full

输出：
    当前目录下生成 tar.gz 文件，内含路径如：
      vipdoc/sh/lday/sh600000.day
      vipdoc/sz/lday/sz000001.day
    工作站端 import_tdx_sync.py 解包后按原路径结构解析。

依赖：仅标准库（tarfile, pathlib, argparse, datetime）
"""

from __future__ import annotations

import argparse
import os
import sys
import tarfile
from datetime import datetime, timedelta
from pathlib import Path


def collect_day_files(
    tdx_root: Path,
    markets: list[str],
    recent_days: int | None = None,
    only_codes: list[str] | None = None,
) -> list[Path]:
    """
    扫描 tdx_root/vipdoc/{market}/lday/ 下的 .day 文件。

    参数：
      tdx_root   : TDX 安装根目录
      markets    : 市场列表，如 ["sh","sz"]
      recent_days: 若指定，只取 mtime 在最近 N 天内的文件（用于增量）
      only_codes : 若指定，只取这些 ts_code 对应的 .day（如 ["000001.SZ"]）

    返回：.day 文件绝对路径列表
    """
    files: list[Path] = []
    cutoff = None
    if recent_days is not None:
        cutoff = datetime.now() - timedelta(days=recent_days)

    for market in markets:
        lday_dir = tdx_root / "vipdoc" / market / "lday"
        if not lday_dir.is_dir():
            print(f"[warn] 目录不存在，跳过: {lday_dir}", file=sys.stderr)
            continue

        for f in lday_dir.glob("*.day"):
            # 增量筛选
            if cutoff is not None:
                mtime = datetime.fromtimestamp(f.stat().st_mtime)
                if mtime < cutoff:
                    continue

            # 代码筛选
            if only_codes is not None:
                # sz000001.day -> 000001.SZ
                code6 = f.stem[2:]  # 去掉 sh/sz 前缀
                ts = f"{code6}.{market.upper()}"
                if ts not in only_codes:
                    continue

            files.append(f)

    files.sort()
    return files


def make_tar_gz(
    day_files: list[Path],
    tdx_root: Path,
    out_path: Path,
) -> int:
    """
    将 .day 文件打包为 tar.gz，保持相对路径结构。
    返回打包文件数。
    """
    count = 0
    with tarfile.open(out_path, "w:gz") as tar:
        for f in day_files:
            # arcname 保持相对 tdx_root 的路径，如 vipdoc/sh/lday/sh600000.day
            arcname = f.relative_to(tdx_root).as_posix()
            tar.add(str(f), arcname=arcname)
            count += 1

    return count


def main():
    ap = argparse.ArgumentParser(
        description="TDX 本地 .day 文件打包为 tar.gz（供工作站端导入）"
    )
    ap.add_argument(
        "--tdx-root",
        required=True,
        help='TDX 安装根目录，如 "D:\\Stocks\\平安证券"',
    )
    ap.add_argument(
        "--markets",
        default="sh,sz",
        help="市场列表，逗号分隔，默认 sh,sz（北交所加 bj）",
    )
    ap.add_argument(
        "--full",
        action="store_true",
        default=False,
        help="全量模式：不筛选 mtime，打包所有 .day 文件",
    )
    ap.add_argument(
        "--recent-days",
        type=int,
        default=None,
        help="只打包最近 N 天内修改的 .day 文件（增量模式；与 --full 互斥）",
    )
    ap.add_argument(
        "--only-codes",
        default=None,
        help="只打包指定 ts_code，逗号分隔，如 000001.SZ,600000.SH",
    )
    ap.add_argument(
        "--out",
        default=None,
        help="输出 tar.gz 路径（默认 tdx_day_YYYYMMDD.tar.gz）",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="只列出将要打包的文件，不实际打包",
    )

    args = ap.parse_args()

    tdx_root = Path(args.tdx_root).expanduser().resolve()
    if not tdx_root.exists():
        raise SystemExit(f"TDX 根目录不存在: {tdx_root}")

    if args.full and args.recent_days is not None:
        raise SystemExit("--full 与 --recent-days 互斥，请只选其一")

    markets = [m.strip().lower() for m in args.markets.split(",") if m.strip()]
    only_codes = None
    if args.only_codes:
        only_codes = [c.strip() for c in args.only_codes.split(",") if c.strip()]

    out_path = Path(args.out) if args.out else Path(f"tdx_day_{datetime.now():%Y%m%d}.tar.gz")

    # --full 表示不筛选 mtime；否则若给了 --recent-days 则按 mtime 筛选
    effective_recent = None if args.full else args.recent_days

    day_files = collect_day_files(
        tdx_root=tdx_root,
        markets=markets,
        recent_days=effective_recent,
        only_codes=only_codes,
    )

    if not day_files:
        print("未找到任何 .day 文件，退出。")
        sys.exit(0)

    if args.dry_run:
        print(f"[dry-run] 共 {len(day_files)} 个 .day 文件将打包：")
        for f in day_files[:20]:
            print(f"  {f.relative_to(tdx_root).as_posix()}")
        if len(day_files) > 20:
            print(f"  ... 共 {len(day_files)} 个")
        return

    count = make_tar_gz(day_files, tdx_root, out_path)
    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"打包完成：{out_path}  ({count} 个文件, {size_mb:.1f} MB)")
    print("下一步：将 tar.gz 传输到工作站，运行 import_tdx_sync.py 解包入库。")


if __name__ == "__main__":
    main()
