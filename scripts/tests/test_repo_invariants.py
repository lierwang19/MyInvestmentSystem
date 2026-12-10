"""Executable repository invariants replacing prose rules from AGENTS.md / CLAUDE.md.

Checks enforced mechanically:
1. No raw get_db_connection() calls outside web/backend/database.py (must use get_db()).
2. Every web/backend/api/*.py module is registered in web/backend/main.py.
3. Every view imported by web/frontend/src/router/index.ts exists on disk.
4. Every /api/... endpoint called by web/frontend/src/services/*.ts matches a FastAPI route.
5. config/scoring.yaml structural & direction invariants (lower_better, ignore_if_le_zero,
   positive anchors, weights sum to 1.0, else fallback in all tiers/buckets).
6. Database init_db() & init_reference_db() are idempotent and create expected core tables.
7. No unsafe SQL string concatenation (+, %, .format) in web/backend/api/*.py execute() calls.
"""

from __future__ import annotations

import ast
import math
import re
import sqlite3
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT / "web" / "backend"
API_DIR = BACKEND_DIR / "api"
FRONTEND_SRC = ROOT / "web" / "frontend" / "src"


def _is_appledouble(path: Path) -> bool:
    if not path.name.startswith("._"):
        return False
    try:
        return path.read_bytes()[:4] == b"\x00\x05\x16\x07"
    except OSError:
        return False


def _iter_py_files(base: Path):
    for path in sorted(base.rglob("*.py")):
        if "__pycache__" in path.parts or _is_appledouble(path):
            continue
        yield path


def test_no_raw_get_db_connection_outside_database():
    """Enforce get_db() context manager instead of manual get_db_connection()."""
    offenders: list[str] = []
    allowed = BACKEND_DIR / "database.py"
    for path in _iter_py_files(BACKEND_DIR):
        if path == allowed:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else None)
                if name == "get_db_connection":
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert offenders == [], f"Use get_db() instead of get_db_connection(): {offenders}"


def test_all_api_modules_registered_in_main():
    """Every module in web/backend/api/*.py must be registered in main.py."""
    main_src = (BACKEND_DIR / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(main_src)
    registered: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "include_router"
            and node.args
        ):
            first = node.args[0]
            if isinstance(first, ast.Attribute) and isinstance(first.value, ast.Name):
                registered.add(first.value.id)

    api_modules = {
        p.stem
        for p in API_DIR.glob("*.py")
        if not p.name.startswith("_") and not _is_appledouble(p)
    }
    missing = sorted(api_modules - registered)
    assert missing == [], f"API modules not registered via include_router in main.py: {missing}"


def test_frontend_router_views_exist():
    """Every view referenced by web/frontend/src/router/index.ts must exist on disk."""
    router_file = FRONTEND_SRC / "router" / "index.ts"
    text = router_file.read_text(encoding="utf-8")
    referenced = re.findall(r"import\(\s*['\"]\.\./views/([^'\"]+)['\"]\s*\)", text)
    assert referenced, "Expected at least one lazy view import in router/index.ts"
    missing = [v for v in referenced if not (FRONTEND_SRC / "views" / v).exists()]
    assert missing == [], f"Router references missing view files: {missing}"


def test_frontend_service_paths_match_backend_routes():
    """Every /api/... path in web/frontend/src/services/*.ts must match a FastAPI route."""
    from web.backend.main import app

    route_patterns: list[re.Pattern[str]] = []
    for path in app.openapi().get("paths", {}).keys():
        if not path.startswith("/api"):
            continue
        pat = "^" + re.sub(r"\{[^/]+\}", r"[^/]+", path.rstrip("/")) + "/?$"
        route_patterns.append(re.compile(pat))

    assert route_patterns, "FastAPI app registered zero /api routes"

    mismatches: list[tuple[str, str]] = []
    services_dir = FRONTEND_SRC / "services"
    for ts_file in sorted(services_dir.glob("*.ts")):
        if _is_appledouble(ts_file) or ts_file.name.endswith(".test.ts"):
            continue
        text = ts_file.read_text(encoding="utf-8")
        # Match single/double quoted strings and template literals starting with /api/
        for match in re.finditer(r"(['\"`])(/api/(?:(?!\1).)+)\1", text):
            raw = match.group(2)
            # Strip trailing query string (literal ?... or trailing ${qs}/${params})
            cleaned = raw.split("?", 1)[0]
            cleaned = re.sub(r"\$\{(?:qs|params|query[^}]*)\}$", "", cleaned)
            # Replace template path expressions ${...} with a single path segment token
            norm = re.sub(r"\$\{[^}]+\}", "PARAM", cleaned).rstrip("/")
            if not any(rx.match(norm) for rx in route_patterns):
                mismatches.append((ts_file.name, raw))

    assert mismatches == [], f"Frontend service paths missing from FastAPI app: {mismatches}"


def test_scoring_yaml_invariants():
    """Enforce structural and directional invariants on config/scoring.yaml."""
    cfg = yaml.safe_load((ROOT / "config" / "scoring.yaml").read_text(encoding="utf-8"))
    positives = cfg["positives"]

    weights = positives["weights"]
    assert math.isclose(sum(weights.values()), 1.0, abs_tol=1e-6), f"Weights must sum to 1.0: {weights}"

    for factor_name in ("pb", "pe_ttm"):
        factor = positives[factor_name]
        assert factor["direction"] == "lower_better", f"{factor_name} direction must be lower_better"
        assert factor.get("ignore_if_le_zero") is True, f"{factor_name} must set ignore_if_le_zero: true"
        assert factor["anchor_default"] > 0, f"{factor_name} anchor_default must be > 0"
        tiers = factor["tiers"]
        assert any("else" in t for t in tiers), f"{factor_name} tiers missing else fallback"
        for ind, val in factor["anchors_by_industry"].items():
            assert isinstance(val, (int, float)) and val > 0, f"Invalid anchor {factor_name}.{ind}={val}"

    dist = positives["distance_from_1y_low"]
    assert dist["direction"] == "lower_better"
    assert any("else" in b for b in dist["buckets"]), "distance_from_1y_low buckets missing else fallback"


def test_init_db_and_reference_db_idempotent(monkeypatch, tmp_path):
    """init_db() and init_reference_db() must be idempotent on fresh SQLite files."""
    from web.backend import database

    user_db = tmp_path / "user_data.db"
    ref_db = tmp_path / "reference_data.db"
    monkeypatch.setattr(database, "DB_PATH", str(user_db))
    monkeypatch.setattr(database, "REFERENCE_DB_PATH", str(ref_db))

    database.init_db()
    database.init_db()
    database.init_reference_db()
    database.init_reference_db()

    with sqlite3.connect(user_db) as conn:
        user_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for expected in ("accounts", "brokers", "holdings", "transactions", "capital_flows", "system_settings"):
        assert expected in user_tables, f"Missing table {expected} in user_data.db"

    with sqlite3.connect(ref_db) as conn:
        ref_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for expected in ("fx_rates", "industry_valuation_daily", "industry_valuation_summary"):
        assert expected in ref_tables, f"Missing table {expected} in reference_data.db"


def test_no_unsafe_sql_concatenation_in_api():
    """Reject raw + / % / .format() SQL string construction inside execute() calls."""
    offenders: list[str] = []
    for path in _iter_py_files(API_DIR):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("execute", "executemany")
                and node.args
            ):
                sql_arg = node.args[0]
                if isinstance(sql_arg, ast.BinOp) and isinstance(sql_arg.op, (ast.Add, ast.Mod)):
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno} (BinOp)")
                elif (
                    isinstance(sql_arg, ast.Call)
                    and isinstance(sql_arg.func, ast.Attribute)
                    and sql_arg.func.attr == "format"
                ):
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno} (.format)")
    assert offenders == [], f"Unsafe SQL concatenation in execute(): {offenders}"
