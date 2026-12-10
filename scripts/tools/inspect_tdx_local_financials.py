#!/usr/bin/env python3
"""Read-only investigation of local TDX financial files; writes CSV/JSON evidence only.

No third-party packages or network access are required. Field definitions:
https://help.tdx.com.cn/quant/docs/markdown/TdxQuant.md/mindoc-1h10m001ic888.html
"""
import argparse
import csv
import datetime as dt
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import struct
import zipfile


FIELDS = {
    1: "basic_eps_ytd", 4: "bvps", 64: "paid_in_capital",
    72: "total_equity", 95: "net_profit_ytd_yuan",
    96: "parent_profit_ytd_yuan", 238: "total_shares",
    271: "parent_equity_yuan", 276: "net_profit_ttm_yuan",
    308: "parent_profit_ttm_wanyuan", 314: "announcement_yymmdd",
}
HEADER = struct.Struct("<hIHIII")
ITEM = struct.Struct("<6scI")


def number(value):
    # TDX uses very large negative floats as missing-value sentinels.
    return value if math.isfinite(value) and abs(value) < 1e30 else None


def divide(a, b):
    return a / b if a is not None and b is not None and b > 0 else None


def date_string(value):
    if value is None or value <= 0:
        return None
    return dt.datetime.strptime(f"{int(value):06d}", "%y%m%d").date().isoformat()


def header(path):
    with path.open("rb") as f:
        data = f.read(HEADER.size)
    version, period, count, reserved, record_size, unused = HEADER.unpack(data)
    dt.datetime.strptime(str(period), "%Y%m%d")
    if count and (record_size % 4 or not 4 <= record_size <= 40000):
        raise ValueError(f"Invalid record size: {path}: {record_size}")
    return dict(filename=path.name, bytes=path.stat().st_size,
                version=version, period=period, count=count,
                fields=record_size // 4 if count else 0,
                record_size_raw=record_size)


def parse(path):
    meta = header(path)
    if not meta["count"]:
        return {}, meta
    blob = path.read_bytes()
    table_end = HEADER.size + meta["count"] * ITEM.size
    if table_end > len(blob):
        raise ValueError(f"Truncated index: {path}")
    rows = {}
    raw_records = {}
    duplicate_codes = set()
    conflicting_codes = set()
    offsets = set()
    invalid_values = 0
    for i in range(meta["count"]):
        code, marker, offset = ITEM.unpack_from(blob, HEADER.size + i * ITEM.size)
        code = code.decode("ascii")
        if len(code) != 6 or not code.isdigit():
            raise ValueError(f"Invalid code in {path}: {code}")
        if offset < table_end or offset + meta["record_size_raw"] > len(blob):
            raise ValueError(f"Out-of-bounds record: {path}: {code}")
        if offset in offsets:
            raise ValueError(f"Duplicate record offset: {path}: {code}")
        offsets.add(offset)
        values = struct.unpack_from(f"<{meta['fields']}f", blob, offset)
        invalid_values += sum(number(v) is None for v in values)
        raw = blob[offset:offset + meta["record_size_raw"]]
        if code in raw_records:
            duplicate_codes.add(code)
            if raw != raw_records[code]:
                conflicting_codes.add(code)
                rows.pop(code, None)
            continue
        raw_records[code] = raw
        rows[code] = values
    meta["missing_or_nonfinite_cells"] = invalid_values
    meta["sha256"] = hashlib.sha256(blob).hexdigest()
    meta["duplicate_codes"] = sorted(duplicate_codes)
    meta["conflicting_codes_excluded"] = sorted(conflicting_codes)
    meta["usable_unique_codes"] = len(rows)
    return rows, meta


def field(values, index):
    return number(values[index - 1]) if index <= len(values) else None


def read_dbf(path):
    blob = path.read_bytes()
    count = struct.unpack_from("<I", blob, 4)[0]
    start, size = struct.unpack_from("<HH", blob, 8)
    fields = []
    offset = 1
    for pos in range(32, start - 1, 32):
        if blob[pos] == 13:
            break
        name = blob[pos:pos + 11].split(b"\0")[0].decode("ascii")
        width = blob[pos + 16]
        fields.append((name, offset, width))
        offset += width
    if offset != size or start + size * count > len(blob):
        raise ValueError("Invalid DBF layout")
    rows = {}
    for i in range(count):
        row = blob[start + i * size:start + (i + 1) * size]
        if row[:1] == b"*":
            continue
        data = {name: row[o:o + w].decode("gb18030").strip()
                for name, o, w in fields}
        rows[(data["SC"], data["GPDM"])] = data
    return rows


def write_csv(path, rows):
    if not rows:
        return
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tdx-root", type=Path, default=Path("/path/to/tdx_client"))
    ap.add_argument("--market-db", type=Path, default=Path("data/market.db"))
    ap.add_argument("--output", type=Path, default=Path("output/tdx-local-financial-review"))
    args = ap.parse_args()
    out = args.output
    out.mkdir(parents=True, exist_ok=True)
    cw = args.tdx_root / "vipdoc/cw"
    inventory = [header(p) for p in sorted(cw.glob("gpcw*.dat"))]
    valid = [m for m in inventory if m["count"]]
    latest = max(valid, key=lambda m: m["period"])
    period = latest["period"]
    year = period // 10000
    # Compare TTM by both direct FN308 and current YTD + last FY - prior YTD.
    periods = {period, (year - 1) * 10000 + 1231,
               (year - 1) * 10000 + period % 10000}
    data = {}
    parsed_meta = []
    for p in sorted(periods):
        rows, meta = parse(cw / f"gpcw{p}.dat")
        data[p] = rows
        parsed_meta.append(meta)
    latest_rows = data[period]
    core_rows = []
    for code, vals in latest_rows.items():
        record = dict(code=code, period=period)
        record.update({label: field(vals, index) for index, label in FIELDS.items()})
        record["announcement_date"] = date_string(field(vals, 314))
        core_rows.append(record)
    write_csv(out / "latest_report_core_fields.csv", core_rows)
    write_csv(out / "file_inventory.csv", inventory)
    cached = read_dbf(args.tdx_root / "T0002/hq_cache/base.dbf")
    codes = {"600000.SH": "浦发银行", "600097.SH": "开创国际",
             "000001.SZ": "平安银行", "300059.SZ": "东方财富",
             "600519.SH": "贵州茅台", "601398.SH": "工商银行"}
    conn = sqlite3.connect(args.market_db.resolve().as_uri() + "?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    conn.row_factory = sqlite3.Row
    comparisons, raw_samples, cache_samples = [], [], []
    try:
        for ts_code, name in codes.items():
            code, market = ts_code.split(".")
            vals = latest_rows[code]
            prev_fy = data[(year - 1) * 10000 + 1231][code]
            prev_ytd = data[(year - 1) * 10000 + period % 10000][code]
            blob = (args.tdx_root / f"vipdoc/{market.lower()}/lday/{market.lower()}{code}.day").read_bytes()
            if len(blob) % 32:
                raise ValueError(f"Truncated day file: {ts_code}")
            day = max(struct.iter_unpack("<IIIIIfII", blob), key=lambda r: r[0])
            quote_date = dt.datetime.strptime(str(day[0]), "%Y%m%d").date().isoformat()
            announcement = date_string(field(vals, 314))
            if announcement is None or announcement > quote_date:
                raise ValueError(f"Report unavailable at quote date: {ts_code}")
            close = day[4] / 100
            eps_ttm = field(vals, 1) + field(prev_fy, 1) - field(prev_ytd, 1)
            profit_ttm = field(vals, 96) + field(prev_fy, 96) - field(prev_ytd, 96)
            direct_ttm = field(vals, 308) * 10000
            basic = cached[("1" if market == "SH" else "0", code)]
            cache_samples.append(basic)
            cached_bvps = float(basic["TZMGJZ"])
            cached_shares = float(basic["ZGB"]) * 10000
            db_period = dt.datetime.strptime(str(period), "%Y%m%d").date().isoformat()
            db_fin = conn.execute(
                "SELECT bvps,eps_ttm,announce_date,source FROM fin_indicators_q "
                "WHERE ts_code=? AND period_end=?", (ts_code, db_period)).fetchone()
            db_val = conn.execute(
                "SELECT trade_date,pb,pe_ttm,method FROM daily_valuation "
                "WHERE ts_code=? AND trade_date<=? ORDER BY trade_date DESC LIMIT 1",
                (ts_code, quote_date)).fetchone()
            comparisons.append(dict(
                ts_code=ts_code, name=name, quote_date=quote_date, raw_close=close,
                report_period=db_period, announcement_date=announcement,
                gpcw_bvps=field(vals, 4), gpcw_eps_ttm_from_basic_eps=eps_ttm,
                pb_from_gpcw_bvps=divide(close, field(vals, 4)),
                pe_from_basic_eps_ttm=divide(close, eps_ttm),
                parent_profit_ttm_from_three_reports=profit_ttm,
                parent_profit_ttm_from_fn308_yuan=direct_ttm,
                ttm_profit_relative_diff=divide(abs(profit_ttm - direct_ttm), abs(direct_ttm)),
                report_total_shares=field(vals, 238),
                pe_from_fn308_report_shares=divide(close * field(vals, 238), direct_ttm),
                cache_update_date=basic["GXRQ"], cache_report_month=basic["ZBNB"],
                cache_TZMGJZ_bvps_candidate=cached_bvps,
                pb_from_cache_bvps_candidate=divide(close, cached_bvps),
                cache_current_shares_candidate=cached_shares,
                pe_mixed_dates_not_current=divide(close * cached_shares, direct_ttm),
                db_same_period_bvps=db_fin["bvps"] if db_fin else None,
                db_same_period_eps_ttm=db_fin["eps_ttm"] if db_fin else None,
                db_same_period_pb=divide(close, db_fin["bvps"]) if db_fin else None,
                db_same_period_pe_ttm=divide(close, db_fin["eps_ttm"]) if db_fin else None,
                db_same_period_source=db_fin["source"] if db_fin else None,
                db_valuation_date=db_val["trade_date"] if db_val else None,
                db_pb=db_val["pb"] if db_val else None,
                db_pe_ttm=db_val["pe_ttm"] if db_val else None,
            ))
            raw = dict(ts_code=ts_code, period=period)
            raw.update({f"FN{i + 1}": number(v) for i, v in enumerate(vals)})
            raw_samples.append(raw)
    finally:
        conn.close()
    write_csv(out / "sample_comparison.csv", comparisons)
    write_csv(out / "sample_raw_all_fields.csv", raw_samples)
    write_csv(out / "sample_basic_cache.csv", cache_samples)
    ttm_audit = []
    previous_fy = data[(year - 1) * 10000 + 1231]
    previous_ytd = data[(year - 1) * 10000 + period % 10000]
    for code in sorted(set(latest_rows) & set(previous_fy) & set(previous_ytd)):
        operands = [field(latest_rows[code], 96), field(previous_fy[code], 96),
                    field(previous_ytd[code], 96), field(latest_rows[code], 308)]
        if any(v is None for v in operands):
            continue
        a, b, c, d = operands
        calculated, direct = a + b - c, d * 10000
        relative = abs(calculated - direct) / max(abs(calculated), abs(direct), 1)
        ttm_audit.append(dict(code=code, derived_parent_profit_ttm=calculated,
                              direct_fn308_yuan=direct, relative_diff=relative))
    write_csv(out / "ttm_crosscheck.csv", sorted(ttm_audit, key=lambda r: r["relative_diff"], reverse=True))
    zip_path = cw / latest["filename"].replace(".dat", ".zip")
    zip_equal = None
    if zip_path.exists():
        with zipfile.ZipFile(zip_path) as z:
            zip_equal = hashlib.sha256(z.read(latest["filename"])).hexdigest() == parsed_meta[-1]["sha256"]
    unchanged = all(hashlib.sha256((cw / m["filename"]).read_bytes()).hexdigest() == m["sha256"] for m in parsed_meta)
    summary = dict(dat_files=len(inventory), nonempty_dat_files=len(valid),
                   empty_dat_files=len(inventory) - len(valid), latest_nonempty=latest,
                   newer_empty_files=[m["filename"] for m in inventory if not m["count"] and m["period"] > period],
                   parsed_files=parsed_meta, latest_zip_dat_identical=zip_equal,
                   input_dat_files_unchanged=unchanged, samples=comparisons,
                   ttm_crosscheck=dict(compared=len(ttm_audit),
                       within_0_01_percent=sum(r["relative_diff"] <= 0.0001 for r in ttm_audit),
                       within_1_percent=sum(r["relative_diff"] <= 0.01 for r in ttm_audit)),
                   limitations=["No live broker-screen PB/PE reference was provided.",
                                "TZMGJZ/ZGB basic-cache field interpretations are candidates, not independently screen-verified.",
                                "EPS-TTM and profit/current-share TTM have different denominators and bank preferred-share treatment.",
                                "Latest GPCW is stale; mixed-date values are diagnostics, not current valuation."])
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
