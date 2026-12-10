#!/usr/bin/env python3
"""Read-only price-adjustment acceptance artifacts, with optional online references.

Broker-screen evidence remains separate from Sina/Tencent cross-checks.
"""
import argparse
from bisect import bisect_right
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from dataclasses import asdict
from decimal import Decimal
import hashlib
import json
import re
from pathlib import Path
import struct
import subprocess
import sys
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.etl.tdx_sync.adjust_prices import CorporateAction, DailyBar, forward_adjust, rounded_price


CODES = ("600000.SH", "600097.SH", "000001.SZ", "300059.SZ", "600519.SH",
         "601398.SH", "000651.SZ", "002626.SZ", "600030.SH", "920002.BJ")
EXTRA_WINDOWS = (("600000.SH", "2002-01-01", "2002-12-31"),
                 ("600000.SH", "2009-01-01", "2010-12-31"),
                 ("000001.SZ", "1991-01-01", "1993-12-31"),
                 ("300059.SZ", "2013-01-01", "2015-12-31"),
                 ("600519.SH", "2005-01-01", "2006-12-31"),
                 ("601398.SH", "2010-01-01", "2011-12-31"),
                 ("000651.SZ", "2005-01-01", "2006-12-31"),
                 ("002626.SZ", "2014-01-01", "2016-12-31"),
                 ("600030.SH", "2021-01-01", "2022-12-31"))


def csv_write(path, rows):
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def json_write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def read_day(path):
    blob = path.read_bytes()
    if len(blob) % 32:
        raise ValueError(f"Truncated DAY: {path}")
    result = []
    for date, o, h, l, c, amount, volume, reserved in struct.iter_unpack("<IIIIIfII", blob):
        if reserved & 0xffffff00 == 0xc3640000:
            volume = volume * 100 + (reserved & 0xff)
        result.append(DailyBar(date, *(Decimal(p) / 100 for p in (o, h, l, c)), volume, Decimal(str(amount))))
    return result, hashlib.sha256(blob).hexdigest()


def requests(output, as_of):
    jobs = []
    for ts_code in CODES:
        code, market = ts_code.split(".")
        if market == "BJ":
            continue
        symbol = market.lower() + code
        jobs.append(dict(kind="sina", ts_code=ts_code, filename=f"sina-{symbol}-qfq.js",
                         url=f"https://finance.sina.com.cn/realstock/company/{symbol}/qfq.js"))
    end = f"{as_of[:4]}-{as_of[4:6]}-{as_of[6:]}"
    windows = [(c, "2025-01-01", end) for c in CODES if not c.endswith(".BJ")]
    windows.extend(EXTRA_WINDOWS)
    for ts_code, start, stop in windows:
        code, market = ts_code.split(".")
        symbol = market.lower() + code
        query = urlencode({"param": f"{symbol},day,{start},{stop},640,qfq"})
        jobs.append(dict(kind="tencent", ts_code=ts_code, start=start, end=stop,
                         filename=f"tencent-{symbol}-{start}-{stop}.json",
                         url=f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?{query}"))
    return jobs


def fetch(job, folder, refresh):
    path = folder / job["filename"]
    info = dict(job)
    if refresh or not path.exists():
        run = subprocess.run(["curl", "-4fsS", "--connect-timeout", "10", "--max-time", "35",
                              "--retry", "1", job["url"], "-o", str(path)], capture_output=True, text=True)
        if run.returncode:
            info["error"] = run.stderr[-500:]
            return info
    if not path.exists():
        info["error"] = "No cached response"
    else:
        info["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    return info


def compare_broker(folder, calculations, corporate_actions, out):
    reports, differences, seen_codes = [], [], set()
    for path in sorted(folder.iterdir()):
        if path.suffix.lower() not in (".txt", ".csv"):
            continue
        match = re.search(r"(SH|SZ|BJ)[#_-]?(\d{6})", path.stem, re.I)
        if not match:
            continue
        ts_code = f"{match[2]}.{match[1].upper()}"
        if ts_code not in calculations:
            continue
        if ts_code in seen_codes:
            raise ValueError(f"Duplicate broker export for {ts_code}")
        seen_codes.add(ts_code)
        blob = path.read_bytes()
        try:
            text = blob.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = blob.decode("gb18030")
        if "前复权" not in "\n".join(text.splitlines()[:3]):
            raise ValueError(f"Broker export lacks explicit forward-adjusted header: {path}")
        by_mode = {m: dict(compared=0, exact=0, within_one_cent=0, over_cent=0, maximum=Decimal(0))
                   for m in ("ratio", "affine")}
        seen, skipped_later, missing = set(), 0, 0
        anchor = max(calculations[ts_code]["affine"])
        for line in text.splitlines():
            tokens = re.split(r"[\t, ]+", line.strip())
            if len(tokens) < 5 or not re.fullmatch(r"\d{4}[/-]?\d{2}[/-]?\d{2}", tokens[0]):
                continue
            date = int(tokens[0].replace("/", "").replace("-", ""))
            if date in seen:
                raise ValueError(f"Duplicate date in broker export: {ts_code} {date}")
            seen.add(date)
            if date > anchor:
                skipped_later += 1
                continue
            if date not in calculations[ts_code]["affine"]:
                missing += 1
                continue
            reference = dict(zip(("open", "high", "low", "close"), map(Decimal, tokens[1:5])))
            for mode, stats in by_mode.items():
                for field, price in reference.items():
                    expected = rounded_price(price)
                    actual = getattr(calculations[ts_code][mode][date], field)
                    diff = abs(actual - expected)
                    stats["compared"] += 1
                    stats["exact"] += int(diff == 0)
                    stats["within_one_cent"] += int(diff <= Decimal("0.01"))
                    stats["over_cent"] += int(diff > Decimal("0.01"))
                    stats["maximum"] = max(stats["maximum"], diff)
                    if diff:
                        differences.append(dict(ts_code=ts_code, date=date, mode=mode, field=field,
                                                calculated=actual, broker=expected, difference=diff))
        if not seen or by_mode["affine"]["compared"] == 0:
            raise ValueError(f"Broker export contains no comparable prices: {path}")
        later_actions = [e.date for e in corporate_actions[ts_code]
                         if e.category in (1, 11, 12) and anchor < e.date <= max(seen)]
        if later_actions:
            raise ValueError(f"Broker reference has a later adjustment anchor: {ts_code} {later_actions}")
        reports.append(dict(ts_code=ts_code, file=path.name, sha256=hashlib.sha256(blob).hexdigest(),
                            exported_dates=len(seen), skipped_later_than_anchor=skipped_later,
                            missing_local_dates=missing, modes=by_mode))
    if seen_codes != set(calculations):
        raise ValueError(f"Missing broker exports: {sorted(set(calculations) - seen_codes)}")
    csv_write(out / "broker_discrepancies.csv", differences)
    json_write(out / "broker_comparison.json", reports)
    return reports


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tdx-root", type=Path, default=Path("/path/to/tdx_client"))
    ap.add_argument("--events", type=Path, default=Path("output/tdx-official-gbbq-review/official_events.csv"))
    ap.add_argument("--as-of", default="20261023")
    ap.add_argument("--fetch-reference", action="store_true")
    ap.add_argument("--broker-dir", type=Path)
    ap.add_argument("--output", type=Path, default=Path("output/tdx-qfq-review"))
    args = ap.parse_args()
    out = args.output
    source = out / "source"
    source.mkdir(parents=True, exist_ok=True)
    event_map = defaultdict(list)
    with args.events.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            market = {"0": "SZ", "1": "SH", "2": "BJ"}.get(row["market"])
            ts_code = f"{row['code']}.{market}"
            if ts_code not in CODES:
                continue
            event_map[ts_code].append(CorporateAction(int(row["event_date"]),
                *(Decimal(row[f"value{i}"]) for i in range(1, 5)), category=int(row["category"])))
    calculations, summaries, expected_rows = {}, [], []
    for ts_code in CODES:
        code, market = ts_code.split(".")
        path = args.tdx_root / f"vipdoc/{market.lower()}/lday/{market.lower()}{code}.day"
        bars, digest = read_day(path)
        results = {mode: forward_adjust(bars, event_map[ts_code], mode=mode, as_of=int(args.as_of))
                   for mode in ("ratio", "affine")}
        calculations[ts_code] = {mode: {b.raw.date: b for b in result.bars} for mode, result in results.items()}
        rows = []
        for ratio, affine in zip(results["ratio"].bars, results["affine"].bars):
            rows.append(dict(date=ratio.raw.date, raw_open=ratio.raw.open, raw_high=ratio.raw.high,
                raw_low=ratio.raw.low, raw_close=ratio.raw.close, ratio_multiplier=ratio.multiplier,
                ratio_open=ratio.open, ratio_high=ratio.high, ratio_low=ratio.low, ratio_close=ratio.close,
                affine_multiplier=affine.multiplier, affine_offset=affine.offset,
                affine_open=affine.open, affine_high=affine.high, affine_low=affine.low, affine_close=affine.close,
                raw_volume=ratio.raw.volume, raw_amount=ratio.raw.amount))
        csv_write(out / f"{ts_code}-calculated.csv", rows)
        csv_write(out / f"{ts_code}-event_steps.csv", [asdict(step) for step in results["ratio"].steps])
        # Export concrete event-boundary / earlier-price points for broker comparison.
        chosen_dates = {results["ratio"].bars[-1].raw.date}
        dates = list(calculations[ts_code]["ratio"])
        for step in results["ratio"].steps:
            i = bisect_right(dates, step.date - 1)
            for j in (i - 21, i - 2, i - 1, i, i + 1):
                if 0 <= j < len(dates):
                    chosen_dates.add(dates[j])
        for date in sorted(chosen_dates):
            r, a = calculations[ts_code]["ratio"][date], calculations[ts_code]["affine"][date]
            for field in ("open", "high", "low", "close"):
                expected_rows.append(dict(ts_code=ts_code, date=date, field=field,
                    raw=getattr(r.raw, field), ratio=getattr(r, field), affine=getattr(a, field), broker_value=""))
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise AssertionError(f"Source DAY changed during validation: {path}")
        summaries.append(dict(ts_code=ts_code, raw_sha256=digest,
                              bars=len(results["ratio"].bars), events=len(results["ratio"].steps),
                              anchor_date=results["ratio"].anchor_date,
                              ignored_future_events=results["ratio"].ignored_future_events,
                              latest_price_unchanged=all(r.bars[-1].close == r.bars[-1].raw.close for r in results.values())))
    csv_write(out / "broker_expected_points.csv", expected_rows)
    jobs = requests(out, args.as_of)
    if args.fetch_reference:
        with ThreadPoolExecutor(max_workers=4) as pool:
            reference_jobs = list(pool.map(lambda job: fetch(job, source, True), jobs))
    else:
        reference_jobs = [dict(job, error="No cached response") if not (source / job["filename"]).exists()
                          else dict(job, sha256=hashlib.sha256((source / job["filename"]).read_bytes()).hexdigest()) for job in jobs]
    reference_summaries, discrepancies = [], []
    for job in reference_jobs:
        info = dict(job)
        if info.get("error"):
            reference_summaries.append(info)
            continue
        try:
            text = (source / job["filename"]).read_text(encoding="utf-8-sig")
            ts_code = job["ts_code"]
            if job["kind"] == "sina":
                payload = json.JSONDecoder().raw_decode(text[text.index("{"):])[0]
                factors = sorted((int(r["d"].replace("-", "")), Decimal(r["f"])) for r in payload["data"])
                fdates = [r[0] for r in factors]
                anchor = max(calculations[ts_code]["ratio"])
                anchor_factor = factors[bisect_right(fdates, anchor) - 1][1]
                compared, over_cent, max_price_diff, max_factor_diff = 0, 0, Decimal(0), Decimal(0)
                for date, adjusted in calculations[ts_code]["ratio"].items():
                    i = bisect_right(fdates, date) - 1
                    if i < 0:
                        continue
                    factor = anchor_factor / factors[i][1]
                    max_factor_diff = max(max_factor_diff, abs(adjusted.multiplier - factor))
                    for field in ("open", "high", "low", "close"):
                        reference_price = rounded_price(getattr(adjusted.raw, field) * factor)
                        diff = abs(getattr(adjusted, field) - reference_price)
                        compared += 1
                        max_price_diff = max(max_price_diff, diff)
                        if diff > Decimal("0.01"):
                            over_cent += 1
                            discrepancies.append(dict(provider="sina", ts_code=ts_code, date=date,
                                mode="ratio", field=field, calculated=getattr(adjusted, field),
                                reference=reference_price, difference=diff))
                info.update(compared_price_cells=compared, cells_over_one_cent=over_cent,
                            max_price_difference=max_price_diff, max_factor_difference=max_factor_diff)
            else:
                payload = json.loads(text)
                symbol = ts_code[-2:].lower() + ts_code[:6]
                records = payload.get("data", {}).get(symbol, {}).get("qfqday")
                if not records:
                    raise ValueError("No qfqday records returned")
                by_mode = {m: dict(compared=0, exact=0, over_cent=0, maximum=Decimal(0)) for m in ("ratio", "affine")}
                for rec in records:
                    date = int(rec[0].replace("-", ""))
                    if date not in calculations[ts_code]["ratio"]:
                        continue
                    prices = dict(zip(("open", "close", "high", "low"), map(Decimal, rec[1:5])))
                    for mode, counts in by_mode.items():
                        actual = calculations[ts_code][mode][date]
                        for field, price in prices.items():
                            reference_price = rounded_price(price)
                            diff = abs(getattr(actual, field) - reference_price)
                            counts["compared"] += 1
                            counts["exact"] += int(diff == 0)
                            counts["over_cent"] += int(diff > Decimal("0.01"))
                            counts["maximum"] = max(counts["maximum"], diff)
                            if diff > Decimal("0.01"):
                                discrepancies.append(dict(provider="tencent", ts_code=ts_code, date=date,
                                    mode=mode, field=field, calculated=getattr(actual, field),
                                    reference=reference_price, difference=diff))
                info["modes"] = by_mode
                info["returned_bars"] = len(records)
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            info["error"] = str(exc)
        reference_summaries.append(info)
    csv_write(out / "reference_discrepancies.csv", discrepancies)
    broker = compare_broker(args.broker_dir, calculations, event_map, out) if args.broker_dir else None
    acceptance = None
    if broker:
        cells = sum(r["modes"]["affine"]["compared"] for r in broker)
        exact = sum(r["modes"]["affine"]["exact"] for r in broker)
        over_cent = sum(r["modes"]["affine"]["over_cent"] for r in broker)
        missing = sum(r["missing_local_dates"] for r in broker)
        acceptance = dict(client_mode="affine (equal-ratio setting unchecked; see captured evidence)",
                          tolerance_yuan="0.01", compared_price_cells=cells,
                          exactly_equal_cells=exact, different_by_one_cent=cells - exact - over_cent,
                          over_tolerance_cells=over_cent, missing_local_dates=missing,
                          passed_with_one_cent_tolerance=over_cent == 0 and missing == 0,
                          passed_strict_cent_equality=exact == cells and missing == 0)
    json_write(out / "summary.json", dict(as_of=args.as_of, local_calculations=summaries,
        references=reference_summaries,
        broker_exports=broker,
        broker_acceptance=acceptance,
        broker_screen_acceptance="actual broker export compared; see per-stock statistics" if broker else "pending actual client export/screen evidence",
        production_changed=False))
    print(json.dumps(dict(stocks=len(summaries), bars=sum(r["bars"] for r in summaries),
                         references=len(reference_summaries), reference_errors=sum(bool(r.get("error")) for r in reference_summaries),
                         discrepancy_cells=len(discrepancies)), ensure_ascii=False))


if __name__ == "__main__":
    main()
