# -*- coding: utf-8 -*-
"""Read-only deduct net profit (扣非归母净利润) TTM valuation helpers."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import closing
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Mapping, Sequence

from scripts.etl.tdx_sync.formats import parse_financial
from web.backend.services import valuation_data

logger = logging.getLogger(__name__)

DEDUCT_LOW_RATIO_THRESHOLD = 0.5
CANONICAL_SIGNATURE_TABLES = frozenset(
    {"market_valuation", "market_raw_daily", "records", "imports", "market_metadata"}
)
_PERIOD_RE = re.compile(r"^([0-9]{4})-(03-31|06-30|09-30|12-31)$")
_BATCH_SIZE = 400
_ZIP_CACHE_MAX = 16
_SHA_CACHE_MAX = 64

# (parent_profit_ytd, parent_profit_ttm, deduct_profit_ytd, deduct_profit_ttm, announce_date)
_ProfitEntry = tuple[float | None, float | None, float | None, float | None, str]
_FileIdentity = tuple[str, int, int, int, int]

_ZIP_CACHE_LOCK = threading.Lock()
_ZIP_CACHE: OrderedDict[_FileIdentity, dict[str, _ProfitEntry]] = OrderedDict()
_SHA_CACHE: OrderedDict[_FileIdentity, str] = OrderedDict()

_EMPTY_METRICS = {
    "pe_deduct_ttm": None,
    "deduct_is_loss": False,
    "deduct_profit_ttm": None,
    "parent_profit_ttm": None,
    "deduct_profit_ratio_exact": None,
    "deduct_profit_ratio_pct": None,
    "deduct_profit_flag": None,
    "deduct_period_end": None,
}


def empty_deduct_metrics() -> dict:
    return dict(_EMPTY_METRICS)


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def has_canonical_signature_tables(tables: set[str], mv_cols: set[str]) -> bool:
    """True when conn has the full canonical schema required for input_signature checks."""
    return CANONICAL_SIGNATURE_TABLES.issubset(tables) and "input_signature" in mv_cols


def verified_valuations(conn: sqlite3.Connection, ts_codes: Sequence[str], day: str) -> dict[str, dict]:
    """Run canonical valuation_data.results() on an existing read-only connection."""
    if not ts_codes or not day:
        return {}
    prev_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        return valuation_data.results(conn, list(dict.fromkeys(ts_codes)), day)
    finally:
        conn.row_factory = prev_factory


def _file_stat_tuple(path: Path) -> tuple[int, int, int, int]:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
    except OSError:
        return (0, 0, 0, 0)


def _file_identity(path: Path) -> _FileIdentity | None:
    try:
        resolved = path.resolve()
        st = resolved.stat()
        return (os.fspath(resolved), st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _file_sha256(path: Path) -> str | None:
    ident = _file_identity(path)
    if ident is None:
        return None
    with _ZIP_CACHE_LOCK:
        cached = _SHA_CACHE.get(ident)
        if cached is not None:
            _SHA_CACHE.move_to_end(ident)
            return cached
    try:
        digest = hashlib.sha256()
        with open(ident[0], "rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        value = digest.hexdigest()
    except OSError:
        return None
    with _ZIP_CACHE_LOCK:
        _SHA_CACHE[ident] = value
        _SHA_CACHE.move_to_end(ident)
        while len(_SHA_CACHE) > _SHA_CACHE_MAX:
            _SHA_CACHE.popitem(last=False)
    return value


def _ro_sqlite_uri(path: Path) -> str:
    return path.resolve().as_uri() + "?mode=ro"


def cache_token(market_db_path: str | Path) -> tuple:
    """Signature covering catalog SQLite metadata and all candidate local financial ZIP stats."""
    try:
        tdx_root = Path(market_db_path).resolve().parent / "tdx_local"
        if not tdx_root.is_dir():
            return ()
        resolved_root = tdx_root.resolve()
    except OSError:
        return ()

    catalog = resolved_root / "catalog.sqlite"
    cat_stats = (
        _file_stat_tuple(catalog),
        _file_stat_tuple(Path(str(catalog) + "-wal")),
        _file_stat_tuple(Path(str(catalog) + "-shm")),
    )
    entries: list[str] = []

    if catalog.is_file():
        try:
            with closing(sqlite3.connect(_ro_sqlite_uri(catalog), uri=True, timeout=5.0)) as cat:
                cat_tables = {
                    r[0] for r in cat.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('current_downloads', 'downloads')"
                    ).fetchall()
                }
                if "downloads" in cat_tables:
                    for source_key, sha, rel_path in cat.execute(
                        "SELECT source_key, sha256, local_path FROM downloads WHERE source='financial' ORDER BY source_key, sha256"
                    ).fetchall():
                        if not rel_path:
                            continue
                        candidate = (resolved_root / rel_path).resolve()
                        if candidate.is_file() and candidate.is_relative_to(resolved_root):
                            st = _file_stat_tuple(candidate)
                            entries.append(f"dl|{source_key}|{sha}|{os.fspath(candidate)}|{st}")
        except (sqlite3.Error, OSError, ValueError):
            entries.append("cat_err")

    raw_base = resolved_root / "raw" / "financial"
    if raw_base.is_dir():
        try:
            for pdir in sorted(raw_base.iterdir(), key=lambda p: p.name):
                if not (pdir.is_dir() and len(pdir.name) == 8 and pdir.name.isdigit()):
                    continue
                resolved_dir = pdir.resolve()
                if not resolved_dir.is_relative_to(resolved_root):
                    continue
                for item in sorted(resolved_dir.iterdir(), key=lambda p: p.name):
                    if not item.name.endswith(".zip"):
                        continue
                    resolved = item.resolve()
                    if resolved.is_file() and resolved.is_relative_to(resolved_root):
                        st = _file_stat_tuple(resolved)
                        entries.append(f"raw|{pdir.name}|{os.fspath(resolved)}|{st}")
        except OSError:
            entries.append("raw_err")

    digest = hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()
    return (cat_stats, digest)


def _prior_periods(period_end: str) -> tuple[str, str] | None:
    match = _PERIOD_RE.match(period_end or "")
    if not match:
        return None
    year = int(match.group(1))
    mmdd = match.group(2)
    if mmdd == "12-31":
        return None
    return (f"{year - 1}-12-31", f"{year - 1}-{mmdd}")


def _resolve_tdx_root(conn: sqlite3.Connection) -> Path | None:
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        name = row[1] if len(row) > 1 else ""
        filename = row[2] if len(row) > 2 else ""
        if name == "main" and filename and filename != ":memory:":
            tdx_root = Path(filename).resolve().parent / "tdx_local"
            return tdx_root if tdx_root.is_dir() else None
    return None


def _load_imported_financial_shas(conn: sqlite3.Connection, periods: set[str]) -> dict[str, str]:
    key_to_period = {p.replace("-", ""): p for p in periods if _PERIOD_RE.match(p)}
    if not key_to_period:
        return {}
    cols = {r[1] for r in conn.execute("PRAGMA table_info(imports)").fetchall()}
    if not {"source", "source_key", "sha256"}.issubset(cols):
        return {}
    keys = sorted(key_to_period)
    marks = ",".join("?" for _ in keys)
    out: dict[str, str] = {}
    for source_key, sha in conn.execute(
        f"SELECT source_key, sha256 FROM imports WHERE source='financial' AND source_key IN ({marks})",
        keys,
    ).fetchall():
        if sha:
            out[key_to_period[source_key]] = str(sha)
    return out


def _matches_expected_sha(path: Path, expected_sha: str | None) -> bool:
    if not expected_sha:
        return False
    actual = _file_sha256(path)
    return actual is not None and actual == expected_sha


def _find_period_zips(
    tdx_root: Path,
    periods: set[str],
    expected_shas: Mapping[str, str],
) -> dict[str, Path]:
    """Locate official gpcw ZIP path matching the committed imports SHA-256 inside tdx_root.

    Periods without a committed ``imports.sha256`` are skipped instead of falling back
    to unpinned downloads on disk, preventing unimported revisions from mixing in.
    """
    found: dict[str, Path] = {}
    sha_map = {p: str(s).strip() for p, s in expected_shas.items() if s and str(s).strip()}
    key_to_period = {p.replace("-", ""): p for p in periods if _PERIOD_RE.match(p) and p in sha_map}
    if not key_to_period:
        return found

    resolved_root = tdx_root.resolve()
    catalog_path = resolved_root / "catalog.sqlite"
    if catalog_path.is_file():
        try:
            with closing(sqlite3.connect(_ro_sqlite_uri(catalog_path), uri=True, timeout=5.0)) as cat:
                has_downloads = cat.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='downloads'"
                ).fetchone()
                if has_downloads:
                    pinned_keys = sorted(key_to_period)
                    marks = ",".join("?" for _ in pinned_keys)
                    for source_key, sha, rel_path in cat.execute(
                        f"SELECT source_key, sha256, local_path FROM downloads "
                        f"WHERE source='financial' AND source_key IN ({marks})",
                        pinned_keys,
                    ).fetchall():
                        period = key_to_period[source_key]
                        expected = sha_map[period]
                        if not rel_path or sha != expected or period in found:
                            continue
                        candidate = (resolved_root / rel_path).resolve()
                        if (
                            candidate.is_file()
                            and candidate.is_relative_to(resolved_root)
                            and _matches_expected_sha(candidate, expected)
                        ):
                            found[period] = candidate
        except (sqlite3.Error, OSError, ValueError) as exc:
            logger.warning("deduct_valuation: failed reading tdx catalog.sqlite: %s", exc)

    raw_base = resolved_root / "raw" / "financial"
    for source_key, period in key_to_period.items():
        if period in found:
            continue
        pdir = (raw_base / source_key).resolve()
        if not pdir.is_dir() or not pdir.is_relative_to(resolved_root):
            continue
        expected = sha_map[period]
        direct = (pdir / f"{expected}.zip").resolve()
        if (
            direct.is_file()
            and direct.is_relative_to(resolved_root)
            and _matches_expected_sha(direct, expected)
        ):
            found[period] = direct
            continue
        candidates: list[tuple[tuple[int, str], Path]] = []
        try:
            for item in pdir.glob("*.zip"):
                resolved = item.resolve()
                if not resolved.is_file() or not resolved.is_relative_to(resolved_root):
                    continue
                stat = resolved.stat()
                candidates.append(((stat.st_mtime_ns, resolved.name), resolved))
        except OSError:
            continue
        for _, candidate in sorted(candidates, key=lambda pair: pair[0], reverse=True):
            if _matches_expected_sha(candidate, expected):
                found[period] = candidate
                break

    return found


def _load_zip_profit_map(
    zip_path: Path,
    period_end: str,
) -> dict[str, _ProfitEntry]:
    """Parse and cache {ts_code: (parent_ytd, parent_ttm, deduct_ytd, deduct_ttm, announce_date)}."""
    cache_key = _file_identity(zip_path)
    if cache_key is None:
        return {}
    with _ZIP_CACHE_LOCK:
        cached = _ZIP_CACHE.get(cache_key)
        if cached is not None:
            _ZIP_CACHE.move_to_end(cache_key)
            return cached

    try:
        rows, _ = parse_financial(zip_path, period_end)
    except Exception as exc:
        logger.warning("deduct_valuation: failed parsing %s (%s): %s", zip_path.name, period_end, exc)
        return {}

    parsed: dict[str, _ProfitEntry] = {}
    for rec in rows:
        code = rec.get("ts_code")
        if not code:
            continue
        p_ytd = rec.get("parent_profit_ytd")
        p_ttm = rec.get("parent_profit_ttm")
        d_ytd = rec.get("deduct_profit_ytd")
        d_ttm = rec.get("deduct_profit_ttm")
        ann = str(rec.get("announce_date") or "").strip()
        parsed[code] = (
            float(p_ytd) if _finite(p_ytd) else None,
            float(p_ttm) if _finite(p_ttm) else None,
            float(d_ytd) if _finite(d_ytd) else None,
            float(d_ttm) if _finite(d_ttm) else None,
            ann,
        )

    with _ZIP_CACHE_LOCK:
        _ZIP_CACHE[cache_key] = parsed
        _ZIP_CACHE.move_to_end(cache_key)
        while len(_ZIP_CACHE) > _ZIP_CACHE_MAX:
            _ZIP_CACHE.popitem(last=False)
    return parsed


def _load_records_profit_entries(
    conn: sqlite3.Connection,
    needed: set[tuple[str, str]],
) -> dict[tuple[str, str], _ProfitEntry]:
    """Read persisted deduct profit tuples from market.db records(source='financial')."""
    entries: dict[tuple[str, str], _ProfitEntry] = {}
    announce_rank: dict[tuple[str, str], str] = {}
    if not needed:
        return entries

    by_period: dict[str, list[str]] = {}
    for code, period_end in needed:
        if _PERIOD_RE.match(period_end):
            by_period.setdefault(period_end, []).append(code)

    for period_end, codes in by_period.items():
        source_key = period_end.replace("-", "")
        unique_codes = sorted(set(codes))
        for offset in range(0, len(unique_codes), _BATCH_SIZE):
            batch = unique_codes[offset:offset + _BATCH_SIZE]
            marks = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT ts_code, payload FROM records "
                f"WHERE source='financial' AND source_key=? AND ts_code IN ({marks})",
                [source_key] + batch,
            ).fetchall()
            for ts_code, payload_text in rows:
                if not payload_text:
                    continue
                try:
                    payload = json.loads(payload_text)
                except (TypeError, ValueError):
                    continue
                if "deduct_profit_ttm" not in payload and "deduct_profit_ytd" not in payload:
                    continue
                key = (ts_code, period_end)
                ann = str(payload.get("announce_date") or "").strip()
                prev_ann = announce_rank.get(key)
                if prev_ann is not None and ann < prev_ann:
                    continue
                p_ytd = payload.get("parent_profit_ytd")
                p_ttm = payload.get("parent_profit_ttm")
                d_ytd = payload.get("deduct_profit_ytd")
                d_ttm = payload.get("deduct_profit_ttm")
                entries[key] = (
                    float(p_ytd) if _finite(p_ytd) else None,
                    float(p_ttm) if _finite(p_ttm) else None,
                    float(d_ytd) if _finite(d_ytd) else None,
                    float(d_ttm) if _finite(d_ttm) else None,
                    ann,
                )
                announce_rank[key] = ann
    return entries


def _fill_entries_from_zips(
    tdx_root: Path | None,
    needed: set[tuple[str, str]],
    entries: dict[tuple[str, str], _ProfitEntry],
    expected_shas: Mapping[str, str],
) -> None:
    if tdx_root is None or not needed or not expected_shas:
        return
    missing = [pair for pair in needed if pair not in entries]
    if not missing:
        return
    periods = {period for _, period in missing if _PERIOD_RE.match(period)}
    zip_map = _find_period_zips(tdx_root, periods, expected_shas=expected_shas)
    loaded = {period: _load_zip_profit_map(zp, period) for period, zp in zip_map.items()}
    for code, period in missing:
        period_data = loaded.get(period)
        if period_data and code in period_data:
            entries[(code, period)] = period_data[code]


def _entry_matches_valuation(entry: _ProfitEntry, info: Mapping[str, object]) -> bool:
    """Reject deduct entries whose announcement date or parent_profit_ttm disagrees with valuation."""
    _, src_p_ttm, _, _, src_ann = entry
    val_ann = str(info.get("announce_date") or "").strip()
    if val_ann and src_ann and src_ann != val_ann:
        return False
    val_p_ttm = info.get("parent_profit_ttm")
    if _finite(val_p_ttm) and _finite(src_p_ttm):
        if not math.isclose(float(src_p_ttm), float(val_p_ttm), rel_tol=1e-4, abs_tol=1.0):
            return False
    return True


def _resolve_deduct_profit_ttm(
    code: str,
    period_end: str,
    entries: Mapping[tuple[str, str], _ProfitEntry],
) -> float | None:
    """Resolve deduct net profit TTM in yuan, treating TDX FN309 == 0.0 as a missing sentinel."""
    cur = entries.get((code, period_end))
    if cur is None:
        return None
    p_ytd, _, d_ytd, d_ttm, _ = cur
    if _finite(d_ttm) and d_ttm != 0.0:
        return float(d_ttm)

    if period_end.endswith("-12-31"):
        if _finite(d_ytd) and (d_ytd != 0.0 or (_finite(p_ytd) and p_ytd == 0.0)):
            return float(d_ytd)
        return None

    priors = _prior_periods(period_end)
    if priors is None:
        return None
    prev_fy = entries.get((code, priors[0]))
    prev_sq = entries.get((code, priors[1]))
    if prev_fy is None or prev_sq is None:
        return None
    if not (_finite(d_ytd) and _finite(prev_fy[2]) and _finite(prev_sq[2])):
        return None
    if d_ytd != 0.0 or prev_fy[2] != 0.0 or prev_sq[2] != 0.0:
        return float(d_ytd + prev_fy[2] - prev_sq[2])
    if (
        _finite(p_ytd) and p_ytd == 0.0
        and _finite(prev_fy[0]) and prev_fy[0] == 0.0
        and _finite(prev_sq[0]) and prev_sq[0] == 0.0
    ):
        return 0.0
    return None


def _load_market_valuation_meta(
    conn: sqlite3.Connection,
    ts_codes: Sequence[str],
    valuation_dates: Mapping[str, str | None] | None,
    tables: set[str],
) -> dict[str, dict]:
    mv_cols = {r[1] for r in conn.execute("PRAGMA table_info(market_valuation)").fetchall()}
    if not {"ts_code", "trade_date", "pe_status", "details"}.issubset(mv_cols):
        return {}
    verify_sig = has_canonical_signature_tables(tables, mv_cols)
    close_expr = "close" if "close" in mv_cols else "NULL AS close"
    mv_close_expr = "mv.close" if "close" in mv_cols else "NULL AS close"
    meta: dict[str, dict] = {}

    dated_codes: dict[str, list[str]] = {}
    undated_codes: list[str] = []
    for code in dict.fromkeys(ts_codes):
        vdate = str(valuation_dates.get(code) or "").strip() if valuation_dates else ""
        if vdate:
            dated_codes.setdefault(vdate, []).append(code)
        else:
            undated_codes.append(code)

    def _store_parsed(ts: str, close_val, pe_status, details) -> None:
        if pe_status not in ("verified", "not_applicable") or not isinstance(details, dict):
            return
        period_end = str(details.get("period_end") or "").strip()
        if not _PERIOD_RE.match(period_end):
            return
        parent_ttm = details.get("parent_profit_ttm")
        mcap = details.get("total_market_cap")
        if not (_finite(mcap) and mcap > 0):
            shares = (details.get("capital") or {}).get("total_shares")
            if _finite(close_val) and close_val > 0 and _finite(shares) and shares > 0:
                mcap = float(close_val) * float(shares)
            else:
                mcap = None
        meta[ts] = {
            "period_end": period_end,
            "announce_date": str(details.get("announce_date") or "").strip(),
            "parent_profit_ttm": float(parent_ttm) if _finite(parent_ttm) else None,
            "total_market_cap": float(mcap) if _finite(mcap) and mcap > 0 else None,
        }

    def _store(row) -> None:
        ts, _tdate, close_val, pe_status, details_text = row
        if not details_text:
            return
        try:
            details = json.loads(details_text)
        except (TypeError, ValueError):
            return
        _store_parsed(ts, close_val, pe_status, details)

    if verify_sig:
        for offset in range(0, len(undated_codes), _BATCH_SIZE):
            batch = undated_codes[offset:offset + _BATCH_SIZE]
            marks = ",".join("?" for _ in batch)
            for ts, max_date in conn.execute(
                f"SELECT ts_code, MAX(trade_date) FROM market_valuation WHERE ts_code IN ({marks}) GROUP BY ts_code",
                batch,
            ).fetchall():
                if max_date:
                    dated_codes.setdefault(str(max_date), []).append(ts)
        for vdate, codes in dated_codes.items():
            verified = verified_valuations(conn, codes, vdate)
            for ts, vrow in verified.items():
                _store_parsed(ts, vrow.get("close"), vrow.get("pe_status"), vrow.get("details"))
        return meta

    for vdate, codes in dated_codes.items():
        for offset in range(0, len(codes), _BATCH_SIZE):
            batch = codes[offset:offset + _BATCH_SIZE]
            marks = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT ts_code, trade_date, {close_expr}, pe_status, details "
                f"FROM market_valuation "
                f"WHERE trade_date=? AND ts_code IN ({marks})",
                [vdate] + batch,
            ).fetchall()
            for row in rows:
                _store(row)

    for offset in range(0, len(undated_codes), _BATCH_SIZE):
        batch = undated_codes[offset:offset + _BATCH_SIZE]
        marks = ",".join("?" for _ in batch)
        rows = conn.execute(
            f"SELECT mv.ts_code, mv.trade_date, {mv_close_expr}, mv.pe_status, mv.details "
            f"FROM market_valuation mv "
            f"INNER JOIN ("
            f"  SELECT ts_code, MAX(trade_date) AS max_date "
            f"  FROM market_valuation WHERE ts_code IN ({marks}) GROUP BY ts_code"
            f") latest ON mv.ts_code = latest.ts_code AND mv.trade_date = latest.max_date",
            batch,
        ).fetchall()
        for row in rows:
            _store(row)

    return meta


def load_deduct_metrics(
    conn: sqlite3.Connection | None,
    ts_codes: Sequence[str],
    *,
    valuation_dates: Mapping[str, str | None] | None = None,
) -> dict[str, dict]:
    """Compute deduct PE_TTM and earnings-quality flag for each stock code.

    Flag semantics:
    - ``"loss"``: ``deduct_profit_ttm <= 0`` (``pe_deduct_ttm`` is ``None``)
    - ``"low_ratio"``: ``deduct_profit_ttm > 0`` and ``parent_profit_ttm > 0`` and ratio ``< 0.5``
    - ``None``: normal positive deduct earnings or unavailable/unverified source data
    """
    if conn is None or not ts_codes:
        return {}

    tables = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    if "market_valuation" not in tables:
        return {}

    meta_map = _load_market_valuation_meta(conn, ts_codes, valuation_dates, tables)
    if not meta_map:
        return {}

    has_records = "records" in tables
    has_imports = "imports" in tables
    tdx_root = _resolve_tdx_root(conn)
    cur_needed = {(code, info["period_end"]) for code, info in meta_map.items()}
    cur_periods = {period for _, period in cur_needed}
    expected_shas = _load_imported_financial_shas(conn, cur_periods) if (has_imports and tdx_root is not None) else {}
    entries = _load_records_profit_entries(conn, cur_needed) if has_records else {}
    _fill_entries_from_zips(tdx_root, cur_needed, entries, expected_shas=expected_shas)

    prior_needed: set[tuple[str, str]] = set()
    for code, info in meta_map.items():
        period_end = info["period_end"]
        cur = entries.get((code, period_end))
        if cur is None or not _entry_matches_valuation(cur, info):
            continue
        if not (_finite(cur[3]) and cur[3] != 0.0):
            priors = _prior_periods(period_end)
            if priors is not None:
                prior_needed.add((code, priors[0]))
                prior_needed.add((code, priors[1]))

    if prior_needed:
        if has_records:
            entries.update(_load_records_profit_entries(conn, prior_needed))
        prior_periods = {period for _, period in prior_needed}
        prior_shas = _load_imported_financial_shas(conn, prior_periods) if (has_imports and tdx_root is not None) else {}
        _fill_entries_from_zips(tdx_root, prior_needed, entries, expected_shas=prior_shas)

    results: dict[str, dict] = {}
    for code, info in meta_map.items():
        period_end = info["period_end"]
        cur = entries.get((code, period_end))
        if cur is None or not _entry_matches_valuation(cur, info):
            continue
        d_ttm = _resolve_deduct_profit_ttm(code, period_end, entries)
        if d_ttm is None:
            continue
        p_ttm = info["parent_profit_ttm"]
        mcap = info["total_market_cap"]
        ratio_exact = (d_ttm / p_ttm) if (p_ttm is not None and p_ttm > 0) else None
        ratio_pct = round(ratio_exact * 100.0, 1) if (ratio_exact is not None and math.isfinite(ratio_exact)) else None
        if d_ttm <= 0:
            pe_deduct = None
            is_loss = True
            flag = "loss"
        else:
            raw_pe = (mcap / d_ttm) if (mcap is not None and mcap > 0) else None
            pe_deduct = round(raw_pe, 2) if (raw_pe is not None and math.isfinite(raw_pe) and raw_pe > 0) else None
            is_loss = False
            flag = "low_ratio" if (ratio_exact is not None and ratio_exact < DEDUCT_LOW_RATIO_THRESHOLD) else None

        results[code] = {
            "pe_deduct_ttm": pe_deduct,
            "deduct_is_loss": is_loss,
            "deduct_profit_ttm": round(d_ttm, 2),
            "parent_profit_ttm": round(p_ttm, 2) if p_ttm is not None else None,
            "deduct_profit_ratio_exact": ratio_exact,
            "deduct_profit_ratio_pct": ratio_pct,
            "deduct_profit_flag": flag,
            "deduct_period_end": period_end,
        }
    return results
