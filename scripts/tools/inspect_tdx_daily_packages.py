#!/usr/bin/env python3
"""Validate official TDX g4day packages against local .day files, without production writes.

Binary layout reference (MIT):
https://github.com/jing2uo/tdx2db/blob/main/tdx/merge.go
This investigation parser independently validates COD/MD1 layouts and writes evidence.
Only ordinary mainland stock prefixes are used for local comparisons / SQLite tests;
index, fund, bond and other instrument price/volume conventions are not inferred here.
"""
import argparse
from collections import Counter
import csv
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import struct
import tempfile
import zipfile


DAY = struct.Struct("<IIIIIfII")
SAMPLES = ("600000.SH", "600097.SH", "000001.SZ", "300059.SZ",
           "600519.SH", "601398.SH", "920002.BJ", "920000.BJ")


def ordinary_stock(market, code):
    return ((market == "sh" and code.startswith(("60", "68")))
            or (market == "sz" and code.startswith(("00", "30")))
            or (market == "bj" and code.startswith(("43", "83", "87", "92"))))


def write_csv(path, rows):
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def parse_package(path, date):
    datetime.strptime(date, "%Y%m%d")
    blob = path.read_bytes()
    metadata = dict(date=date, bytes=len(blob), sha256=hashlib.sha256(blob).hexdigest(),
                    source_url=f"https://www.tdx.com.cn/products/data/data/g4day/{date}.zip",
                    zip_crc_checked=True, markets={})
    rows = []
    with zipfile.ZipFile(path) as z:
        if len(z.namelist()) != len(set(z.namelist())):
            raise ValueError("Duplicate ZIP member names")
        if z.testzip() is not None:
            raise ValueError("ZIP CRC check failed")
        for market in ("sh", "sz", "bj"):
            cod = z.read(f"{market}{date[2:]}.cod")
            md1 = z.read(f"{market}{date[2:]}.md1")
            if len(cod) % 150 or len(md1) % 512 or len(cod) // 150 != len(md1) // 512:
                raise ValueError(f"Invalid COD/MD1 lengths: {date} {market}")
            codes, seqs = set(), set()
            counts = Counter(total=len(cod) // 150)
            for pos in range(0, len(cod), 150):
                entry = cod[pos:pos + 150]
                code = entry[:6].decode("ascii")
                seq = struct.unpack_from("<H", entry, 32)[0]
                if len(code) != 6 or not code.isdigit() or code in codes or seq in seqs:
                    raise ValueError(f"Invalid/duplicate code or sequence: {date} {market} {code}")
                codes.add(code)
                seqs.add(seq)
                if (seq + 1) * 512 > len(md1):
                    raise ValueError(f"MD1 sequence out of bounds: {seq}")
                block = md1[seq * 512:(seq + 1) * 512]
                previous, open_, high, low, close = struct.unpack_from("<5d", block, 4)
                volume = struct.unpack_from("<Q", block, 56)[0]
                amount = struct.unpack_from("<d", block, 72)[0]
                if not all(math.isfinite(v) and v >= 0 for v in (previous, open_, high, low, close, amount)):
                    raise ValueError(f"Nonfinite/negative data: {date} {market} {code}")
                if close <= 0:
                    counts["zero_close"] += 1
                    continue
                name = entry[40:72].split(b"\0")[0].decode("gb18030").strip()
                if not name:
                    raise ValueError(f"Empty name: {date} {market} {code}")
                is_stock = ordinary_stock(market, code)
                status = "traded" if volume > 0 else "no_trade"
                if is_stock and volume > 0 and not (0 < low <= min(open_, close) <= max(open_, close) <= high):
                    raise ValueError(f"Invalid stock OHLC: {date} {market} {code}")
                counts["priced"] += 1
                if is_stock:
                    counts["stock_priced"] += 1
                    counts[f"stock_{status}"] += 1
                rows.append(dict(ts_code=f"{code}.{market.upper()}", name=name,
                                 trade_date=f"{date[:4]}-{date[4:6]}-{date[6:]}",
                                 market=market, code=code, ordinary_stock=is_stock,
                                 status=status, prev_close=previous, open=open_, high=high,
                                 low=low, close=close, volume=volume, amount=amount))
            metadata["markets"][market] = dict(counts)
    return rows, metadata


def local_record(path, date):
    """Binary search an ascending .day file; never load all market history."""
    if not path.exists():
        return None, "missing_file"
    size = path.stat().st_size
    if size % DAY.size:
        raise ValueError(f"Truncated local DAY: {path}")
    with path.open("rb") as f:
        left, right = 0, size // DAY.size
        while left < right:
            mid = (left + right) // 2
            f.seek(mid * DAY.size)
            row = DAY.unpack(f.read(DAY.size))
            if row[0] < date:
                left = mid + 1
            elif row[0] > date:
                right = mid
            else:
                volume = row[6]
                if row[7] & 0xffffff00 == 0xc3640000:
                    volume = volume * 100 + (row[7] & 0xff)
                return dict(open=row[1] / 100, high=row[2] / 100, low=row[3] / 100,
                            close=row[4] / 100, amount=row[5], volume=volume), "found"
    return None, "missing_date"


def compare_local(rows, root):
    stats = Counter()
    differences, samples = [], []
    for row in rows:
        if not row["ordinary_stock"]:
            continue
        stats["stock_rows"] += 1
        path = root / f"vipdoc/{row['market']}/lday/{row['market']}{row['code']}.day"
        day, state = local_record(path, int(row["trade_date"].replace("-", "")))
        stats[state] += 1
        sample = dict(ts_code=row["ts_code"], name=row["name"], trade_date=row["trade_date"],
                      status=row["status"], package_close=row["close"],
                      local_close=day["close"] if day else None,
                      package_volume=row["volume"], local_volume=day["volume"] if day else None,
                      package_amount=row["amount"], local_amount=day["amount"] if day else None)
        if row["ts_code"] in SAMPLES:
            samples.append(sample)
        if day is None:
            differences.append(dict(ts_code=row["ts_code"], trade_date=row["trade_date"],
                                    status=row["status"], field=state, package_value=None, local_value=None))
            continue
        price_ok = all(abs(row[k] - day[k]) < 1e-8 for k in ("open", "high", "low", "close"))
        volume_ok = row["volume"] == day["volume"]
        # DAY amount has float32 precision; MD1 amount is float64.
        amount_ok = struct.pack("<f", row["amount"]) == struct.pack("<f", day["amount"])
        stats["ohlc_equal"] += price_ok
        stats["volume_equal"] += volume_ok
        volume_f32_equal = struct.unpack("<f", struct.pack("<f", row["volume"]))[0] == day["volume"]
        stats["volume_equal_or_float32_rounding"] += volume_ok or volume_f32_equal
        stats["amount_equal_after_float32"] += amount_ok
        stats["all_equal_after_float32"] += price_ok and volume_ok and amount_ok
        stats["all_equal_allowing_local_volume_rounding"] += price_ok and (volume_ok or volume_f32_equal) and amount_ok
        for key in ("open", "high", "low", "close", "volume", "amount"):
            equal = (abs(row[key] - day[key]) < 1e-8 if key not in ("volume", "amount")
                     else volume_ok if key == "volume" else amount_ok)
            if not equal:
                differences.append(dict(ts_code=row["ts_code"], trade_date=row["trade_date"],
                                        status=row["status"], field=key,
                                        package_value=row[key], local_value=day[key]))
    return dict(stats), differences, samples


UPSERT = """INSERT INTO daily_price
    (ts_code,trade_date,open,high,low,close,volume,amount) VALUES (?,?,?,?,?,?,?,?)
    ON CONFLICT(ts_code,trade_date) DO UPDATE SET
    open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close,
    volume=excluded.volume, amount=excluded.amount"""


def sqlite_check(by_day):
    """Test real parsed records in a disposable DB with the production column contract."""
    days = sorted(by_day, reverse=True)
    batches = [[(r["ts_code"], r["trade_date"], r["open"], r["high"], r["low"],
                 r["close"], r["volume"], r["amount"]) for r in by_day[d]
                if r["ordinary_stock"] and r["status"] == "traded"] for d in days]
    with tempfile.TemporaryDirectory(prefix="tdx-http-incremental-") as temp:
        db = sqlite3.connect(str(Path(temp) / "validation.sqlite"))
        try:
            db.execute("""CREATE TABLE daily_price (
                ts_code TEXT NOT NULL, trade_date TEXT NOT NULL, open REAL, high REAL,
                low REAL, close REAL, volume REAL, amount REAL,
                PRIMARY KEY(ts_code,trade_date))""")
            def fingerprint():
                rows = db.execute("SELECT ts_code,trade_date,open,high,low,close,volume,amount "
                                  "FROM daily_price ORDER BY ts_code,trade_date").fetchall()
                return len(rows), hashlib.sha256(json.dumps(rows).encode()).hexdigest()
            for batch in batches:
                with db:
                    db.executemany(UPSERT, batch)
            count, digest = fingerprint()
            if count != sum(len(b) for b in batches):
                raise AssertionError("Unexpected row count after out-of-order backfill")
            for batch in reversed(batches):
                with db:
                    db.executemany(UPSERT, batch)
            repeat_count, repeat_digest = fingerprint()
            if (count, digest) != (repeat_count, repeat_digest):
                raise AssertionError("Repeated import changed data")
            # A corrected same-date price must UPDATE, rather than append a duplicate.
            original = batches[0][0]
            corrected = (*original[:5], original[5] + 0.01, *original[6:])
            with db:
                db.execute(UPSERT, corrected)
            got = db.execute("SELECT close FROM daily_price WHERE ts_code=? AND trade_date=?", original[:2]).fetchone()[0]
            if got != corrected[5] or fingerprint()[0] != count:
                raise AssertionError("Correction update failed")
            with db:
                db.execute(UPSERT, original)
            if fingerprint() != (count, digest):
                raise AssertionError("Restoring original package failed")
            return dict(import_order=days, rows=count, repeated_import_same_rows=True,
                        repeated_import_same_content=True, same_date_correction_updates=True,
                        database="temporary isolated SQLite; no production connection")
        finally:
            db.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--package", action="append", required=True, help="YYYYMMDD=/path/package.zip")
    ap.add_argument("--tdx-root", type=Path, default=Path("/path/to/tdx_client"))
    ap.add_argument("--output", type=Path, default=Path("output/tdx-http-daily-review"))
    args = ap.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    by_day, summaries, diffs, samples = {}, [], [], []
    for spec in args.package:
        date, path = spec.split("=", 1)
        if date in by_day:
            raise ValueError(f"Duplicate package date: {date}")
        rows, meta = parse_package(Path(path), date)
        source_dir = args.output / "source"
        source_dir.mkdir(exist_ok=True)
        source = Path(path).read_bytes()
        if hashlib.sha256(source).hexdigest() != meta["sha256"]:
            raise ValueError("Source ZIP changed while being read")
        (source_dir / f"g4day-{date}.zip").write_bytes(source)
        local, delta, sample = compare_local(rows, args.tdx_root)
        meta["local_stock_comparison"] = local
        summaries.append(meta)
        diffs.extend(delta)
        samples.extend(sample)
        by_day[date] = rows
        write_csv(args.output / f"daily_{date}.csv", rows)
    write_csv(args.output / "local_differences.csv", diffs)
    write_csv(args.output / "sample_comparison.csv", samples)
    summary = dict(packages=summaries, isolated_sqlite_test=sqlite_check(by_day),
                   limitations=["Not a production importer or deployed schedule.",
                                "Mainland ordinary-stock prefix scope only for comparisons and import test.",
                                "No-trade rows are exported for diagnosis but not imported as new candles.",
                                "Package date comes from ZIP member filenames; publication delays require retry."])
    (args.output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
