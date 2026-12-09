import sqlite3
from contextlib import contextmanager

import pytest
from fastapi import HTTPException

from web.backend.api import assets


def test_missing_price_does_not_overwrite_any_account_snapshot(monkeypatch):
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript('''
        CREATE TABLE accounts(id TEXT, cash_balance REAL);
        CREATE TABLE holdings(account_id TEXT, ts_code TEXT, quantity INTEGER, total_cost REAL);
        CREATE TABLE asset_history(date TEXT, account_id TEXT, total_assets REAL,
            total_market_value REAL, cash_balance REAL, updated_at TEXT, UNIQUE(date, account_id));
        INSERT INTO accounts VALUES ('a', 100), ('b', 200);
        INSERT INTO holdings VALUES ('a', 'A', 10, 100), ('b', 'B', 10, 100);
    ''')

    @contextmanager
    def db():
        yield conn

    monkeypatch.setattr(assets, 'get_db', db)
    monkeypatch.setattr(assets, 'get_market_prices', lambda: {'A': 10})
    monkeypatch.setattr(assets, '_canonical_latest_trade_day', lambda _c: assets.sh_date_str())
    with pytest.raises(HTTPException) as exc:
        assets.snapshot_assets('all')
    assert exc.value.status_code == 503
    assert conn.execute('SELECT COUNT(*) FROM asset_history').fetchone()[0] == 0


def test_stale_csv_prices_are_not_accepted(monkeypatch, tmp_path):
    (tmp_path / 'market_enriched.csv').write_text(
        'ts_code,latest,snapshot_trade_date\nA,10,2026-10-28\nB,20,2026-11-03\n'
    )
    market = sqlite3.connect(':memory:')
    market.execute('CREATE TABLE market_raw_daily(trade_date TEXT)')
    market.execute("INSERT INTO market_raw_daily VALUES ('2026-11-03')")

    @contextmanager
    def market_db():
        yield market

    monkeypatch.setattr(assets, 'PROJECT_ROOT', str(tmp_path))
    monkeypatch.setattr(assets, 'get_market_db', market_db)
    assert assets.get_market_prices() == {'B': 20.0}


def test_quote_manager_fallback_prices_hk_fof_nq_and_rejects_stale(monkeypatch):
    from web.backend.services import quote_manager as qm_mod

    fake_quotes = {
        '01810.HK': {'price': 24.0, 'quote_time': '2026/12/04 16:08:15'},
        '501220.SH': {'price': 0.675, 'quote_time': '20261204161402'},
        '400218.NQ': {'price': 0.19, 'quote_time': '20261204153337'},
        '03690.HK': {'price': 63.95, 'quote_time': '2026/12/03 16:08:15'},  # stale day -> reject
        '09988.HK': {'price': 83.75, 'quote_time': ''},  # missing date -> reject
    }
    monkeypatch.setattr(qm_mod.quote_manager, 'fetch', lambda codes: {c: fake_quotes[c] for c in codes if c in fake_quotes})

    filled = assets._fallback_quote_manager_prices(
        ['01810.HK', '501220.SH', '400218.NQ', '03690.HK', '09988.HK', 'INVALID'],
        target_day='2026-12-04',
        hk_target_day='2026-12-04',
        hkd_cny_rate=0.85,
    )
    assert filled['01810.HK'] == pytest.approx(24.0 * 0.85)
    assert filled['501220.SH'] == pytest.approx(0.675)
    assert filled['400218.NQ'] == pytest.approx(0.19)
    assert '03690.HK' not in filled
    assert '09988.HK' not in filled
    assert 'INVALID' not in filled


def test_scheduler_removes_monthly_sync_and_formats_valuation_detail():
    from web.backend import scheduler

    assert 'monthly_sync' not in scheduler.DEFAULT_SCHEDULES
    assert 'monthly_sync' not in scheduler.JOB_FUNCTIONS
    assert 'monthly_sync' not in scheduler.CANONICAL_JOB_DESCRIPTIONS

    detail = scheduler._format_canonical_valuation_detail({
        'rows': 5227,
        'pb': {'verified': 5161, 'not_applicable': 58, 'no_trade': 4, 'unmatched': 3, 'stale_financial': 1},
        'pe': {'verified': 3560, 'not_applicable': 1659, 'no_trade': 4, 'unmatched': 3, 'stale_financial': 1},
        'start': '2026-12-04',
        'end': '2026-12-04',
    })
    assert '完成（2026-12-04）：共 5227 只' in detail
    assert 'PB：有效 5161 / 不适用 58 / 停牌/无成交 4 / 未匹配 3 / 财报较旧 1' in detail
    assert 'PE：有效 3560 / 不适用 1659 / 停牌/无成交 4 / 未匹配 3 / 财报较旧 1' in detail


def test_get_last_run_snapshot_is_readonly_and_prefers_newer_status(monkeypatch):
    import json
    from web.backend import database, scheduler

    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE system_settings(key TEXT PRIMARY KEY, value TEXT)')
    persisted = {
        'valuation_build': {
            'date': '20261204', 'time': '19:55', 'updated_at': '2026-12-04T19:55:01.000000+08:00',
            'status': 'running', 'detail': '运行中',
        },
        'asset_snapshot': {
            'date': '20261204', 'time': '22:34', 'updated_at': '2026-12-04T22:34:25.000000+08:00',
            'status': 'ok', 'detail': '已记录 8 个账户快照',
        },
    }
    conn.execute(
        "INSERT INTO system_settings VALUES ('scheduler_last_run', ?)",
        (json.dumps(persisted, ensure_ascii=False),),
    )

    @contextmanager
    def fake_db(*_args, **_kwargs):
        yield conn

    mem_state = {
        'valuation_build': {
            'date': '20261204', 'time': '19:55', 'updated_at': '2026-12-04T19:55:10.000000+08:00',
            'status': 'ok', 'detail': '完成',
        },
        'asset_snapshot': {
            'date': '20261204', 'time': '22:34', 'updated_at': '2026-12-04T22:34:05.000000+08:00',
            'status': 'error', 'detail': '同分钟旧错误',
        },
    }
    def forbid_rw_db(*_args, **_kwargs):
        raise AssertionError("get_last_run_snapshot must use get_db_readonly, not get_db")

    monkeypatch.setattr(database, 'get_db', forbid_rw_db)
    monkeypatch.setattr(database, 'get_db_readonly', fake_db)
    monkeypatch.setattr(scheduler, 'SCHEDULER_LAST_RUN', mem_state)

    snap = scheduler.get_last_run_snapshot()
    # 1) 不得被 DB 中同分钟旧 running 覆盖内存终态 ok
    assert snap['valuation_build']['status'] == 'ok'
    # 2) 同分钟内跨进程重试写入的更新 DB ok 应胜过内存旧 error
    assert snap['asset_snapshot']['status'] == 'ok'
    assert snap['asset_snapshot']['detail'] == '已记录 8 个账户快照'
    # 3) 共享控制字典 SCHEDULER_LAST_RUN 绝不被 GET 路径回写
    assert mem_state['valuation_build']['status'] == 'ok'
    assert mem_state['asset_snapshot']['status'] == 'error'
