#!/usr/bin/env python3
"""Decode official/local GBBQ and compare complete event multisets; no database writes.

Algorithm/key-table reference: rainx/pytdx, pytdx/reader/gbbq_reader.py.
The key table is read as a Python AST string literal; external code is not executed.
"""
import argparse
import ast
from collections import Counter, defaultdict
import csv
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import struct
import zipfile


SOURCE_URL = "https://www.tdx.com.cn/products/data/data/dbf/gbbq.zip"
REFERENCE_URL = "https://raw.githubusercontent.com/rainx/pytdx/master/pytdx/reader/gbbq_reader.py"
COLS = ("market", "code", "event_date", "category", "value1", "value2", "value3", "value4")
SAMPLES = ((1, "600000"), (1, "600097"), (0, "000001"),
           (0, "300059"), (1, "600519"), (1, "601398"), (2, "920002"))


def sha(blob):
    return hashlib.sha256(blob).hexdigest()


def read_keys(source):
    tree = ast.parse(source.decode("utf-8-sig"))
    literals = [ast.literal_eval(node.value) for node in ast.walk(tree)
                if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name)
                and t.id == "hexdump_keys" for t in node.targets)]
    if len(literals) != 1:
        raise ValueError("Expected one explicit GBBQ key table")
    key_blob = bytes.fromhex(literals[0])
    if len(key_blob) < 4168:
        raise ValueError("Truncated key table")
    keys = struct.unpack_from("<1042I", key_blob)
    return keys[:18], [keys[18 + i * 256:18 + (i + 1) * 256] for i in range(4)]


def decode(blob, keys):
    if len(blob) < 4:
        raise ValueError("Truncated GBBQ header")
    count = struct.unpack_from("<I", blob)[0]
    if len(blob) != 4 + count * 29:
        raise ValueError("GBBQ count does not match file size")
    p, (s0, s1, s2, s3) = keys
    rows = []
    for offset in range(4, len(blob), 29):
        clear = bytearray()
        for b in range(offset, offset + 24, 8):
            left, right = struct.unpack_from("<II", blob, b)
            left ^= p[17]
            for j in range(16, 0, -1):
                f = (((s0[left >> 24] + s1[(left >> 16) & 255]) & 0xffffffff)
                     ^ s2[(left >> 8) & 255])
                f = (f + s3[left & 255]) & 0xffffffff
                left, right = (right ^ f ^ p[j]) & 0xffffffff, left
            right ^= p[0]
            clear.extend(struct.pack("<II", right, left))
        clear.extend(blob[offset + 24:offset + 29])
        market, code, date, category, *values = struct.unpack("<B7sIBffff", clear)
        code = code.rstrip(b"\0").decode("ascii")
        if len(code) != 6 or not code.isdigit():
            raise ValueError(f"Invalid market/code: {market}/{code}")
        datetime.strptime(str(date), "%Y%m%d")
        if not all(math.isfinite(v) for v in values):
            raise ValueError(f"Nonfinite value: {code}/{date}")
        rows.append((market, code, date, category, *values))
    return rows


def write_csv(path, rows, columns=COLS):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(columns)
        writer.writerows(rows)


def stats(rows, cutoff):
    counts = Counter(rows)
    key_counts = Counter(r[:4] for r in rows)
    return dict(records=len(rows), securities=len({r[:2] for r in rows}),
                markets=dict(Counter(r[0] for r in rows)),
                unexpected_market_values=dict(Counter(r[0] for r in rows if r[0] not in (0, 1, 2))),
                supported_market_records=sum(r[0] in (0, 1, 2) for r in rows),
                categories=dict(Counter(r[3] for r in rows)),
                min_event_date=min(r[2] for r in rows), max_event_date=max(r[2] for r in rows),
                after_as_of=sum(r[2] > cutoff for r in rows),
                dividend_events_after_as_of=sum(r[2] > cutoff and r[3] == 1 for r in rows),
                pre_1990_rows=sum(r[2] < 19900101 for r in rows),
                duplicate_exact_rows=sum(n - 1 for n in counts.values()),
                duplicate_event_keys=sum(n - 1 for n in key_counts.values()),
                validation_errors=0)


def keymap(rows):
    result = defaultdict(Counter)
    for row in rows:
        result[row[:4]][row[4:]] += 1
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--zip", type=Path, required=True)
    ap.add_argument("--key-source", type=Path, required=True)
    ap.add_argument("--local", type=Path, default=Path("/path/to/tdx_client/T0002/hq_cache/gbbq"))
    ap.add_argument("--baseline-csv", type=Path)
    ap.add_argument("--universe-csv", type=Path, help="Previously verified daily-package CSV with ordinary_stock flags")
    ap.add_argument("--as-of", default="20261023", help="Reporting cutoff only; future events remain exported")
    ap.add_argument("--output", type=Path, default=Path("output/tdx-official-gbbq-review"))
    args = ap.parse_args()
    datetime.strptime(args.as_of, "%Y%m%d")
    cutoff = int(args.as_of)
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    source, reference = args.zip.read_bytes(), args.key_source.read_bytes()
    with zipfile.ZipFile(args.zip) as archive:
        if archive.testzip() is not None:
            raise ValueError("ZIP CRC check failed")
        if archive.namelist().count("gbbq") != 1:
            raise ValueError("Expected exactly one GBBQ member")
        official_blob = archive.read("gbbq")
    local_blob = args.local.read_bytes()
    keys = read_keys(reference)
    official, local = decode(official_blob, keys), decode(local_blob, keys)
    official_counts, local_counts = Counter(official), Counter(local)
    baseline_equal = None
    if args.baseline_csv:
        with args.baseline_csv.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            next(reader)
            baseline = [(int(r[0]), r[1], int(r[2]), int(r[3]), *(float(v) for v in r[4:])) for r in reader]
        baseline_equal = Counter(baseline) == local_counts
        if not baseline_equal:
            raise AssertionError("Independent decoder differs from prior upstream decoder baseline")
    added = list((official_counts - local_counts).elements())
    removed = list((local_counts - official_counts).elements())
    om, lm = keymap(official), keymap(local)
    shared_keys = om.keys() & lm.keys()
    modified_keys = [k for k in shared_keys if om[k] != lm[k]]
    write_csv(output / "official_events.csv", official)
    write_csv(output / "local_events.csv", local)
    write_csv(output / "official_only_rows.csv", added)
    write_csv(output / "local_only_rows.csv", removed)
    sample_rows, sample_stats = [], []
    for market, code in SAMPLES:
        a = [r for r in official if r[:2] == (market, code) and r[3] == 1]
        b = [r for r in local if r[:2] == (market, code) and r[3] == 1]
        for origin, events in (("official", a), ("local", b)):
            sample_rows.extend((origin, *r) for r in sorted(events, key=lambda r: r[2]))
        sample_stats.append(dict(market=market, code=code, official_dividends=len(a),
                                 local_dividends=len(b), all_dividend_rows_equal=Counter(a) == Counter(b),
                                 dividend_rows_equal_through_as_of=Counter(r for r in a if r[2] <= cutoff) == Counter(r for r in b if r[2] <= cutoff)))
    write_csv(output / "sample_dividend_comparison.csv", sample_rows, ("source", *COLS))
    active_comparison = None
    if args.universe_csv:
        with args.universe_csv.open(encoding="utf-8-sig", newline="") as f:
            universe = {(dict(sh=1, sz=0, bj=2)[r["market"]], r["code"])
                        for r in csv.DictReader(f) if r["ordinary_stock"] == "True"}
        active_official = Counter(r for r in official if r[:2] in universe and r[3] == 1 and r[2] <= cutoff)
        active_local = Counter(r for r in local if r[:2] in universe and r[3] == 1 and r[2] <= cutoff)
        active_future = [r for r in added if r[:2] in universe and r[3] == 1 and r[2] > cutoff]
        write_csv(output / "active_stock_new_future_dividends.csv", active_future)
        active_comparison = dict(universe_csv=str(args.universe_csv),
                                 universe_securities=len(universe),
                                 official_dividend_rows_through_as_of=sum(active_official.values()),
                                 local_dividend_rows_through_as_of=sum(active_local.values()),
                                 official_only_dividends_through_as_of=sum((active_official - active_local).values()),
                                 local_only_dividends_through_as_of=sum((active_local - active_official).values()),
                                 all_effective_dividends_equal=active_official == active_local,
                                 official_new_future_dividends=len(active_future))
    source_dir = output / "source"
    source_dir.mkdir(exist_ok=True)
    (source_dir / "gbbq.zip").write_bytes(source)
    (source_dir / "gbbq_reader_upstream.py").write_bytes(reference)
    unchanged = sha(args.local.read_bytes()) == sha(local_blob)
    if not unchanged:
        raise AssertionError("Local source changed during verification")
    summary = dict(source_url=SOURCE_URL, zip_bytes=len(source), zip_sha256=sha(source),
                   zip_crc_valid=True, official_gbbq_bytes=len(official_blob),
                   official_gbbq_sha256=sha(official_blob), local_gbbq_bytes=len(local_blob),
                   local_gbbq_sha256=sha(local_blob), local_source_unchanged=unchanged,
                   key_reference_url=REFERENCE_URL, key_reference_sha256=sha(reference),
                   independent_decoder_matches_prior_baseline=baseline_equal, as_of=args.as_of,
                   active_stock_comparison=active_comparison,
                   official=stats(official, cutoff), local=stats(local, cutoff),
                   comparison=dict(common_exact_rows=sum((official_counts & local_counts).values()),
                                   official_only_rows=len(added), local_only_rows=len(removed),
                                   new_event_keys=len(om.keys() - lm.keys()),
                                   removed_event_keys=len(lm.keys() - om.keys()),
                                   modified_event_keys=len(modified_keys),
                                   new_securities=len({r[:2] for r in official} - {r[:2] for r in local}),
                                   official_only_categories=dict(Counter(r[3] for r in added)),
                                   local_only_categories=dict(Counter(r[3] for r in removed))),
                   samples=sample_stats,
                   limitations=["No production writes or scheduled integration.",
                                "Event differences are recorded, not automatically resolved.",
                                "Future event dates must not be applied before their effective date.",
                                "Markets other than 0/1/2 are retained for diagnosis and must be quarantined for A-share use.",
                                "A pre-1990 date and duplicate event keys require business validation before production use.",
                                "Successful decoding does not validate broker-equivalent adjustment math or server update SLA."])
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
