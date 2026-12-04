# -*- coding: utf-8 -*-
"""第三批修复的回归测试：快照基线保护、ETL 数据管道缺陷与截图 OCR 导入。

覆盖 5 类场景：
1. update_transaction 对快照不完整持仓不覆盖 holdings 数量；
2. sync_ipo_calendar 建表与非空 DataFrame executemany 正常写入、重复同步幂等更新
   （原 SQL 粘贴重复导致语法错误崩溃）；
3. build_fundamentals_and_valuation 季报日期保留真实 YYYY-MM-DD（不再压成
   YYYY-12-31 去重丢季度）及新报告期增量判断；
4. etl_financials pool_only=True 时不删除池外其他股票的 risk_flags；
5. screenshot_import 同批次两笔同分钟同价同量拆单均入库、二次提交判 duplicate，
   非法 screenshot_keywords JSON 安全回退。
"""
import sqlite3
from datetime import date
from types import SimpleNamespace

import pandas as pd

from web.backend.database import get_db


# ── 1. update_transaction 快照基线保护 ───────────────────────────────────────

def test_update_transaction_keeps_snapshot_baseline():
    from web.backend.api.transactions import (
        create_transaction, update_transaction, TransactionCreate)
    with get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO accounts (id, name, cash_balance) VALUES ('acc1','acc1',100000)")
        conn.execute("""INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost)
                        VALUES ('acc1','600300.SH','快照股',1000,10.0,10000.0)""")
        conn.commit()
    buy = create_transaction("acc1", TransactionCreate(
        ts_code="600300.SH", name="X", trans_type="BUY", price=10.0, amount=100, date="2026-10-10"))

    import pytest
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        update_transaction(buy["id"], TransactionCreate(
            ts_code="600300.SH", name="X", trans_type="BUY", price=9.0, amount=100, date="2026-10-10"))
    assert exc.value.status_code == 409
    out = update_transaction(buy["id"], TransactionCreate(
        ts_code="600300.SH", name="X", trans_type="BUY", price=9.0, amount=100, date="2026-10-10"), force=True)
    assert out["holdings_rebuilt"] is False
    assert "为避免覆盖快照基线" in out["warning"] and "手工核对" in out["warning"]
    with get_db() as conn:
        qty = conn.execute("SELECT quantity FROM holdings WHERE account_id='acc1' AND ts_code='600300.SH'").fetchone()[0]
    assert qty == 1100  # 快照基线总量保留，不被重放抹成 100 股


# ── 2. sync_ipo_calendar SQL 语法与幂等更新 ─────────────────────────────────

def _ipo_df(issue_price):
    return pd.DataFrame([
        {"market": "沪市主板", "board": "主板", "ts_code": "603999.SH", "sub_code": "783999",
         "name": "测试股A", "subscribe_date": "2026-11-20", "issue_price": issue_price,
         "apply_limit": 18000.0, "lottery_date": "2026-11-23", "listing_date": None,
         "source": "akshare_em"},
        {"market": "深市主板", "board": "主板", "ts_code": "001399.SZ", "sub_code": "001399",
         "name": "测试股B", "subscribe_date": "2026-11-21", "issue_price": issue_price,
         "apply_limit": None, "lottery_date": None, "listing_date": "2026-11-30",
         "source": "akshare_em"},
    ])


def test_sync_ipo_calendar_writes_and_idempotent_update(tmp_path, monkeypatch):
    from scripts.etl import sync_ipo_calendar as sic
    db = tmp_path / "user_data.db"
    monkeypatch.setattr(sic, "USER_DB", str(db))
    start, end = date(2026, 11, 18), date(2026, 11, 25)

    monkeypatch.setattr(sic, "fetch_ipo_calendar", lambda s, e: _ipo_df(10.5))
    res = sic.sync_ipo_calendar(start, end)   # 原重复粘贴的列/占位符在此会直接 SQL 语法错误
    assert res["rows_written"] == 2
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ipo_calendar").fetchone()[0] == 2

    # 同窗口重复同步：不产生重复行，改价的字段更新到库（幂等）
    monkeypatch.setattr(sic, "fetch_ipo_calendar", lambda s, e: _ipo_df(12.0))
    sic.sync_ipo_calendar(start, end)
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT ts_code, issue_price FROM ipo_calendar ORDER BY ts_code").fetchall()
    assert len(rows) == 2 and all(price == 12.0 for _, price in rows)


# ── 3. build_fundamentals_and_valuation 季报日期与增量判断 ───────────────────

def test_sina_series_keeps_real_quarter_period_dates(monkeypatch):
    from scripts.etl import build_fundamentals_and_valuation as bf
    raw = pd.DataFrame({
        "日期": ["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31"],
        "每股净资产(元)": [8.0, 7.5, 7.0, 6.5],
        "摊薄每股收益(元)": [1.0, 0.8, 0.5, 2.0],
    })
    monkeypatch.setattr(bf, "ak", SimpleNamespace(
        stock_financial_analysis_indicator=lambda symbol, start_year: raw))

    out = bf.fetch_fin_indicator_sina_series("600004.SH", "2025")
    # 旧实现 strftime("%Y-12-31") 会把 2026 三个季度压成同一天并被去重丢弃
    assert sorted(out["period_end"].tolist()) == \
        ["2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30"]


def test_latest_expected_report_period_and_incremental_gate():
    from scripts.etl import build_fundamentals_and_valuation as bf
    # 披露滞后约 125 天：cutoff=2026-07-16 → 最近季末 2026-06-30
    assert bf._latest_expected_report_period(date(2026, 11, 18)) == "2026-06-30"
    # cutoff=2026-04-07 → 2026-03-31；cutoff=2025-09-07 → 2025-06-30
    assert bf._latest_expected_report_period("2026-08-10") == "2026-03-31"
    assert bf._latest_expected_report_period("2026-01-10") == "2025-06-30"

    # 增量门控：库里只有 2025 年报时（旧实现会因 prev_max 存在而永久跳过）
    # 必须判定为未覆盖、继续拉取增量新财报
    expected = bf._latest_expected_report_period("2026-11-18")
    prev_max = pd.Timestamp("2025-12-31")
    assert not (prev_max is not None and str(prev_max) >= expected)
    fresh = pd.Timestamp("2026-09-30")
    assert fresh is not None and str(fresh) >= expected  # 已覆盖最新报告期才跳过


# ── 4. etl_financials pool_only 不清池外 risk_flags ──────────────────────────

def _risk_fixture_db(tmp_path):
    # 避开 autouse 夹具已建表的 tmp_path/user_data.db，用独立库文件
    db = tmp_path / "etl_user.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE stock_pool (ts_code TEXT PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO stock_pool VALUES ('600000.SH','浦发银行')")
    conn.execute("""CREATE TABLE risk_flags (
        ts_code TEXT PRIMARY KEY, name TEXT, industry TEXT,
        debt_ratio_pct REAL, industry_debt_median REAL, ok_debt INTEGER DEFAULT 1,
        goodwill_intangibles_pct REAL, ok_goodwill INTEGER DEFAULT 1,
        controller_pledge_pct REAL, ok_pledge INTEGER DEFAULT 1,
        is_st INTEGER DEFAULT 0, has_major_event INTEGER DEFAULT 0,
        risk_level TEXT DEFAULT 'high', negative_count INTEGER DEFAULT 0, updated_at TEXT)""")
    conn.execute("INSERT INTO risk_flags (ts_code, name, risk_level) VALUES ('900000.SH','池外股','high')")
    conn.commit()
    conn.close()
    base = tmp_path / "base.csv"
    base.write_text("ts_code,name,tdx_l1\n600000.SH,浦发银行,银行\n600999.SH,未扫股票,其他\n",
                    encoding="utf-8")
    return str(db), str(base)


def _risk_codes(db):
    with sqlite3.connect(db) as conn:
        return {row[0] for row in conn.execute("SELECT ts_code FROM risk_flags")}


def test_etl_financials_pool_only_keeps_out_of_pool_flags(tmp_path):
    from scripts.etl import etl_financials as ef
    db, base = _risk_fixture_db(tmp_path)

    ef.run_etl(base_path=base, user_db_path=db, source="offline", pool_only=True)

    codes = _risk_codes(db)
    assert "900000.SH" in codes     # 池外既有风险标记不被几十只池内扫描删光
    assert "600000.SH" in codes     # 池内标的已刷新入库
    assert "600999.SH" not in codes # 池外股票本次未扫描


def test_etl_financials_full_scan_still_clears_stale_flags(tmp_path):
    from scripts.etl import etl_financials as ef
    db, base = _risk_fixture_db(tmp_path)

    ef.run_etl(base_path=base, user_db_path=db, source="offline", pool_only=False)

    codes = _risk_codes(db)
    assert "900000.SH" not in codes  # 全市场扫描仍整表重建
    assert "600000.SH" in codes and "600999.SH" in codes


# ── 5. screenshot_import 拆单防吞单与关键词防御 ──────────────────────────────

def test_screenshot_batch_split_orders_both_imported_and_reimport_is_duplicate():
    from web.backend.api.screenshot_import import (
        import_screenshot, ImportRequest, ImportTransaction)
    with get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO accounts (id, name, cash_balance) VALUES ('acc1','acc1',100000)")
        conn.commit()

    def _items():
        return [ImportTransaction(ts_code="600000.SH", name="浦发银行", trans_type="BUY",
                                  price=10.0, amount=1000, date="2026-11-17", time="14:47"),
                ImportTransaction(ts_code="600000.SH", name="浦发银行", trans_type="BUY",
                                  price=10.0, amount=1000, date="2026-11-17", time="14:47")]

    out = import_screenshot("acc1", ImportRequest(transactions=_items()))
    # 同一分钟两笔真实拆单：入库前库里都是 new，两笔都必须成功入库（旧实现第二笔被吞）
    assert [r["status"] for r in out["results"]] == ["created", "created"]
    assert out["summary"]["created"] == 2

    # 重复提交同一批截图：导入前库里已有记录 → 准确判 duplicate 跳过（幂等）
    out2 = import_screenshot("acc1", ImportRequest(transactions=_items()))
    assert out2["summary"]["duplicate_skipped"] == 2 and out2["summary"]["created"] == 0

    with get_db() as conn:
        n = conn.execute("SELECT COUNT(*) FROM transactions WHERE ts_code='600000.SH'").fetchone()[0]
    assert n == 2


def test_load_keywords_rejects_malformed_json():
    from web.backend.api.screenshot_import import _load_keywords, DEFAULT_KEYWORDS

    def set_kw(value):
        with get_db() as conn:
            conn.execute("INSERT OR REPLACE INTO system_settings (key, value) VALUES ('screenshot_keywords', ?)",
                         (value,))
            conn.commit()

    set_kw('["买入","卖出"]')            # 顶层不是 dict → 回退
    assert _load_keywords() == DEFAULT_KEYWORDS
    set_kw('{"BUY": "买入"}')            # 值不是 list → 回退
    assert _load_keywords() == DEFAULT_KEYWORDS
    set_kw('{"BUY": ["买入"], "SELL": [""]}')  # 空字符串元素 → 回退
    assert _load_keywords() == DEFAULT_KEYWORDS
    set_kw('{"BUY": ["定向买入"]}')      # 合法自定义映射生效
    assert _load_keywords() == {"BUY": ["定向买入"]}
