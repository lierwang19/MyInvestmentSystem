"""Archive status must rely on positive evidence, never absent market data."""
import sqlite3

from web.backend.api import transactions_archive as archive


def test_missing_roster_entry_is_not_evidence_of_delisting():
    roster = {f"{code:06}.SZ": "在市股票" for code in range(3000)}
    assert archive._classify_archived_delist("600519.SH", "贵州茅台", roster) == (False, None, None)
    assert archive._classify_archived_delist("600519.SH", "贵州茅台", {}) == (False, None, None)


def test_confirmed_delisting_and_merger_are_distinguished():
    assert archive._classify_archived_delist("002087.SZ", "新纺退", {})[1] == "delisted"
    assert archive._classify_archived_delist("600837.SH", "海通证券", {})[1] == "merger"


def test_name_loading_escapes_database_uri_and_refreshes_database_changes(tmp_path, monkeypatch):
    path = tmp_path / "市场 # ? 测试.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE market_aggregate_stock (ts_code TEXT, name TEXT)")
        conn.execute("INSERT INTO market_aggregate_stock VALUES ('600519.SH', '贵州茅台')")
    monkeypatch.setattr(archive, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(archive, "MARKET_DB_PATH", str(path))
    (tmp_path / "stock_industry_base.csv").write_text("ts_code,name\n600519.SH,贵州茅台\n", encoding="utf-8")
    assert archive._load_active_stock_names() == {"600519.SH": "贵州茅台"}
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE market_aggregate_stock SET name='示例退'")
    assert archive._load_active_stock_names() == {"600519.SH": "示例退"}
    assert archive._classify_archived_delist("600519.SH", "旧名称", archive._load_active_stock_names())[0] is True
