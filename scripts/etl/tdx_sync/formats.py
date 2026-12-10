"""Validated readers for official TDX daily, financial and corporate-action files."""
from collections import Counter, defaultdict
from datetime import date, datetime
import hashlib
import math
from pathlib import Path
import re
import struct
import zipfile


FIELD_MAP = {1: "eps_ytd", 4: "bvps", 33: "intangible_assets", 35: "goodwill",
             40: "total_assets", 63: "total_liabilities",
             64: "paid_in_capital", 69: "minority_equity", 72: "total_equity",
             95: "profit_ytd", 96: "parent_profit_ytd", 206: "deduct_profit_ytd",
             238: "report_shares",
             240: "b_shares", 241: "h_shares",
             271: "parent_equity", 276: "profit_ttm",
             287: "express_parent_profit", 294: "express_bvps", 315: "express_announce_yymmdd",
             308: "parent_profit_ttm_wanyuan", 309: "deduct_profit_ttm_wanyuan",
             314: "announce_yymmdd"}
_SUPPLEMENTAL_DEDUCT_FIELDS = frozenset({"deduct_profit_ytd", "deduct_profit_ttm_wanyuan"})


def date_key(value):
    value = str(value).replace("-", "")
    if not re.fullmatch(r"[0-9]{8}", value):
        raise ValueError(f"Invalid date: {value}")
    date.fromisoformat(value)
    return value


def iso_date(value):
    value = date_key(value)
    return f"{value[:4]}-{value[4:6]}-{value[6:]}"


def stock_market(code):
    if not re.fullmatch(r"[0-9]{6}", code):
        return None
    if code.startswith(("60", "68")):
        return "SH"
    if code.startswith(("00", "30")):
        return "SZ"
    if code.startswith(("43", "83", "87", "92")):
        return "BJ"
    return None


def check_zip(path):
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)) or sum(i.file_size for i in archive.infolist()) > 256 * 1024 * 1024:
                raise ValueError("Duplicate members or oversized official ZIP")
            if archive.testzip() is not None:
                raise ValueError("Official ZIP CRC failure")
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid official ZIP") from exc


def parse_daily(path, trade_date):
    day = date_key(trade_date)
    check_zip(path)
    rows, market_counts = [], {}
    with zipfile.ZipFile(path) as archive:
        for market in ("SH", "SZ", "BJ"):
            prefix = market.lower() + day[2:]
            try:
                cod, md1 = archive.read(prefix + ".cod"), archive.read(prefix + ".md1")
            except KeyError as exc:
                raise ValueError(f"Missing {market} daily files on {day}") from exc
            if not cod or len(cod) % 150 or len(md1) % 512 or len(cod) // 150 != len(md1) // 512:
                raise ValueError(f"Invalid daily layout: {market}/{day}")
            codes, sequences, counts = set(), set(), Counter(total=len(cod) // 150)
            for pos in range(0, len(cod), 150):
                entry = cod[pos:pos + 150]
                try:
                    code = entry[:6].decode("ascii")
                except UnicodeDecodeError as exc:
                    raise ValueError("Non-ASCII daily code") from exc
                sequence = struct.unpack_from("<H", entry, 32)[0]
                if not re.fullmatch(r"[0-9]{6}", code) or code in codes or sequence in sequences:
                    raise ValueError("Invalid/duplicate daily code or sequence")
                codes.add(code)
                sequences.add(sequence)
                offset = sequence * 512
                if offset + 512 > len(md1):
                    raise ValueError("Daily sequence out of bounds")
                if stock_market(code) != market:
                    continue
                previous, open_, high, low, close = struct.unpack_from("<5d", md1, offset + 4)
                volume = struct.unpack_from("<Q", md1, offset + 56)[0]
                amount = struct.unpack_from("<d", md1, offset + 72)[0]
                if not all(math.isfinite(v) and v >= 0 for v in (previous, open_, high, low, close, amount)):
                    raise ValueError(f"Invalid daily number: {market}/{code}")
                # SZSE/BSE halts publish previous>0 with every traded field zero.
                # Keep them as no_trade evidence instead of pretending they vanished.
                suspended_no_trade = (close == 0 and volume == 0 and open_ == 0
                                      and high == 0 and low == 0 and previous > 0)
                if close == 0 and not suspended_no_trade and volume == 0:
                    counts["stock_zero_close"] += 1
                    continue
                # volume>0 with close==0 still fails the OHLC check below.
                if volume and not (0 < low <= min(open_, close) <= max(open_, close) <= high):
                    raise ValueError(f"Invalid OHLC: {market}/{code}")
                name = entry[40:72].split(b"\0")[0].decode("gb18030").strip()
                if not name:
                    raise ValueError("Empty stock name")
                status = "traded" if volume else "no_trade"
                counts[status] += 1
                rows.append(dict(ts_code=f"{code}.{market}", name=name, market=market,
                    trade_date=iso_date(day), previous=previous, open=open_, high=high,
                    low=low, close=close, volume=volume, amount=amount, status=status))
            if not rows or not (counts["traded"] + counts["no_trade"]):
                raise ValueError(f"No ordinary stocks in {market} daily package")
            market_counts[market] = dict(counts)
    return rows, dict(trade_date=iso_date(day), markets=market_counts)


def parse_financial_index(blob):
    entries = {}
    for line in blob.decode("utf-8-sig").splitlines():
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 3 or not re.fullmatch(r"gpcw[0-9]{8}\.zip", parts[0]):
            raise ValueError("Invalid financial index filename/row")
        period = date_key(parts[0][4:12])
        if not re.fullmatch(r"[0-9a-fA-F]{32}", parts[1]) or not parts[2].isdigit():
            raise ValueError("Invalid financial index hash/size")
        if period in entries:
            raise ValueError("Duplicate period in financial index")
        entries[period] = dict(period=period, filename=parts[0], md5=parts[1].lower(), bytes=int(parts[2]))
    if not entries:
        raise ValueError("Empty financial index")
    return entries


def parse_daily_index(blob):
    text = blob.decode("gb18030")
    dates = sorted(set(re.findall(r"g4day/([0-9]{8})\.zip", text)))
    if not dates:
        raise ValueError("No daily package dates in official listing")
    return [date_key(d) for d in dates]


def finite(value):
    return value if math.isfinite(value) and abs(value) < 1e30 else None


def parse_financial(path, expected_period):
    period = date_key(expected_period)
    check_zip(path)
    with zipfile.ZipFile(path) as archive:
        try:
            blob = archive.read(f"gpcw{period}.dat")
        except KeyError as exc:
            raise ValueError("Financial ZIP period does not match requested period") from exc
    if len(blob) < 20:
        raise ValueError("Truncated financial header")
    version, file_period, count, reserved, width, unused = struct.unpack_from("<hIHIII", blob)
    if str(file_period) != period:
        raise ValueError("Financial header period mismatch")
    if not count:
        if len(blob) != 20:
            raise ValueError("Empty financial file has unexpected body")
        return [], dict(period=iso_date(period), count=0, fields=0, empty=True, issues=[])
    if width % 4 or not 315 * 4 <= width <= 40000 or 20 + count * 11 > len(blob):
        raise ValueError("Invalid financial index/record width")
    raw, issues = defaultdict(list), []
    for i in range(count):
        code_bytes, marker, offset = struct.unpack_from("<6scI", blob, 20 + i * 11)
        try:
            code = code_bytes.decode("ascii")
        except UnicodeDecodeError as exc:
            raise ValueError("Non-ASCII financial code") from exc
        if not re.fullmatch(r"[0-9]{6}", code) or offset < 20 + count * 11 or offset + width > len(blob):
            raise ValueError("Invalid financial record bounds/code")
        market = stock_market(code)
        if market is None:
            continue
        values = struct.unpack_from(f"<{width // 4}f", blob, offset)
        fields = {name: finite(values[index - 1]) for index, name in FIELD_MAP.items()}
        raw[f"{code}.{market}"].append(fields)
    rows = []
    for ts_code, records in raw.items():
        first_core = {k: v for k, v in records[0].items() if k not in _SUPPLEMENTAL_DEDUCT_FIELDS}
        if any(
            {k: v for k, v in rec.items() if k not in _SUPPLEMENTAL_DEDUCT_FIELDS} != first_core
            for rec in records[1:]
        ):
            issues.append(dict(ts_code=ts_code, type="conflicting_financial_core", period=iso_date(period)))
            continue
        record = dict(records[0])
        if len(records) > 1:
            if any(
                rec.get(field) != records[0].get(field)
                for rec in records[1:]
                for field in _SUPPLEMENTAL_DEDUCT_FIELDS
            ):
                for field in _SUPPLEMENTAL_DEDUCT_FIELDS:
                    record[field] = None
                issues.append(dict(ts_code=ts_code, type="conflicting_financial_deduct", period=iso_date(period)))
            issues.append(dict(ts_code=ts_code, type="duplicate_financial_core_deduplicated", period=iso_date(period)))
        announce = record.pop("announce_yymmdd")
        try:
            announce_date = datetime.strptime(f"{int(announce):06d}", "%y%m%d").date().isoformat() if announce else None
        except (ValueError, TypeError):
            announce_date = None
        if announce_date is None or announce_date < iso_date(period):
            issues.append(dict(ts_code=ts_code, type="invalid_announcement_date", period=iso_date(period)))
            continue
        express = record.pop("express_announce_yymmdd")
        try:
            express_date = datetime.strptime(f"{int(express):06d}", "%y%m%d").date().isoformat() if express else None
        except (ValueError, TypeError):
            express_date = None
        record["express_announce_date"] = express_date
        record.update(ts_code=ts_code, period_end=iso_date(period), announce_date=announce_date)
        ttm = record.pop("parent_profit_ttm_wanyuan")
        record["parent_profit_ttm"] = ttm * 10000 if ttm is not None else None
        deduct_ttm = record.pop("deduct_profit_ttm_wanyuan")
        record["deduct_profit_ttm"] = deduct_ttm * 10000 if deduct_ttm is not None else None
        rows.append(record)
    return rows, dict(period=iso_date(period), count=count, fields=width // 4, empty=False, issues=issues)


def decode_gbbq(blob):
    """GBBQ reader based on the previously independently verified block layout."""
    key_blob = bytes.fromhex((Path(__file__).parent / "gbbq_keys.hex").read_text())
    if hashlib.sha256(key_blob).hexdigest() != "0dda18cefbddb62f6dc94af32753d7f2494f141fde0744a2de987a7264eee675":
        raise ValueError("GBBQ lookup table integrity failure")
    keys = struct.unpack_from("<1042I", key_blob)
    p = keys[:18]
    s0, s1, s2, s3 = [keys[18 + i * 256:18 + (i + 1) * 256] for i in range(4)]
    if len(blob) < 4 or len(blob) != 4 + struct.unpack_from("<I", blob)[0] * 29:
        raise ValueError("GBBQ record count mismatch")
    rows, issues = [], []
    for offset in range(4, len(blob), 29):
        clear = bytearray()
        for pos in range(offset, offset + 24, 8):
            left, right = struct.unpack_from("<II", blob, pos)
            left ^= p[17]
            for j in range(16, 0, -1):
                f = (((s0[left >> 24] + s1[(left >> 16) & 255]) & 0xffffffff) ^ s2[(left >> 8) & 255])
                left, right = (right ^ ((f + s3[left & 255]) & 0xffffffff) ^ p[j]) & 0xffffffff, left
            clear.extend(struct.pack("<II", right ^ p[0], left))
        clear.extend(blob[offset + 24:offset + 29])
        market, code_raw, date, category, *values = struct.unpack("<B7sIBffff", clear)
        try:
            code = code_raw.rstrip(b"\0").decode("ascii")
            day = iso_date(date)
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("Invalid decoded GBBQ code/date") from exc
        if not re.fullmatch(r"[0-9]{6}", code) or not all(math.isfinite(v) for v in values):
            raise ValueError("Invalid decoded GBBQ payload")
        exchange = {0: "SZ", 1: "SH", 2: "BJ"}.get(market)
        problem = None
        if exchange is None:
            problem = "unknown_market"
        elif date < 19900101:
            problem = "placeholder_date"
        if problem:
            issues.append(dict(market=market, code=code, event_date=day, type=problem))
        rows.append(dict(row_number=len(rows), market=market, code=code,
            ts_code=f"{code}.{exchange}" if exchange else None, event_date=day,
            category=category, value1=values[0], value2=values[1], value3=values[2], value4=values[3], problem=problem))
    grouped = defaultdict(list)
    for row in rows:
        if not row["problem"]:
            grouped[(row["market"],row["code"],row["event_date"],row["category"])].append(row)
    for key, duplicates in grouped.items():
        if len(duplicates) > 1:
            conflict = len({tuple(r[f"value{i}"] for i in range(1,5)) for r in duplicates}) > 1
            kind = "conflicting_event_key" if conflict else "duplicate_event_key"
            issues.append(dict(market=key[0],code=key[1],event_date=key[2],category=key[3],type=kind))
            if conflict:
                for row in duplicates:
                    row["problem"] = kind
    return rows, dict(count=len(rows), issues=issues)


def parse_gbbq(path):
    check_zip(path)
    with zipfile.ZipFile(path) as archive:
        try:
            return decode_gbbq(archive.read("gbbq"))
        except KeyError as exc:
            raise ValueError("Official ZIP has no GBBQ") from exc
