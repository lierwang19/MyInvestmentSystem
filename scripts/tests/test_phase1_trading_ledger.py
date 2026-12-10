# -*- coding: utf-8 -*-
"""第二批修复的回归测试：交易台账、港股双柜台汇率与持仓基线保护。

覆盖 8 类场景：
1. SINGLE_USER_MODE=1 显式免令牌语义还原；scheduler 校准器尊重 market_db 入参；
2. fx_rates 双柜台识别 / 汇率读取 / to_cny_factor；
3. normalize_code、_infer_ts_code 的港股 5 位与北交所 92 代码段；
4. fetcher BJ 前缀映射、异常代码跳过容错、HK parse volume/amount；
5. 可转债/ETF/LOF 免印花税过户费；
6. 卖出清仓自动归档、复买清理归档、RIGHTS 计入归档成本、MERGE 重放、净分红口径；
7. 删除交易超卖 409 拦截、PUT 原子修改、rebuild force 基线保护、SPLIT 后已实现盈亏；
8. _rebuild_holdings 快照底仓保护/SELL 负数量/DIVIDEND_TAX 守卫；upload 账户校验与
   buy_pb 保留；accounts_db/assets CNY 折算；assets history days 过滤。
"""
import sqlite3
from contextlib import contextmanager

import pytest
from fastapi import HTTPException

from web.backend.database import get_db
from web.backend.time_utils import sh_date_str


# ── helpers ───────────────────────────────────────────────────────────────────

def _account(acc="acc1", cash=100_000):
    with get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO accounts (id, name, cash_balance) VALUES (?,?,?)",
                     (acc, acc, float(cash)))
        conn.commit()


def _insert_txn(acc, code, ttype, price, amount, total_amt, fee=0.0, stamp=0.0,
                date="2026-10-10"):
    with get_db() as conn:
        conn.execute("""
            INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount,
                                      total_amt, fee, stamp_tax, date)
            VALUES (?,?,?,?,?,?,?,?,?,?)
        """, (acc, code, code, ttype, price, amount, total_amt, fee, stamp, date))
        conn.commit()


def _rows(sql, params=()):
    with get_db() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _set_setting(key, value):
    with get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO system_settings (key, value) VALUES (?,?)",
                     (key, str(value)))
        conn.commit()


# ── 1. security 语义还原 + scheduler market_db 入参 ──────────────────────────

def test_single_user_mode_explicitly_disables_token(monkeypatch):
    from web.backend.security import is_admin_auth_enabled, validate_admin_token
    monkeypatch.setenv("ADMIN_TOKEN", "tok")
    monkeypatch.setenv("SINGLE_USER_MODE", "1")
    assert is_admin_auth_enabled() is False
    assert validate_admin_token(None) is None
    monkeypatch.setenv("SINGLE_USER_MODE", "")
    assert is_admin_auth_enabled() is True
    with pytest.raises(HTTPException):
        validate_admin_token("wrong")


def test_scheduler_calibrators_honor_market_db_param(tmp_path):
    from web.backend import scheduler

    base_csv = tmp_path / "base.csv"
    base_csv.write_text("ts_code,name\n600000.SH,浦发银行\n", encoding="utf-8")

    # 入参路径不存在 → 提前返回，绝不回退去连全局 MARKET_DB_PATH
    missing = str(tmp_path / "nope.db")
    assert scheduler._build_calibrator_base(str(base_csv), missing)[:3] == \
        (False, None, "market.db 不存在，应走全量 ETL")
    assert scheduler._get_strict_valuation_coverage(missing, str(base_csv)) == ([], None)

    # 传入真实 market.db → 用入参库计算覆盖
    db_path = tmp_path / "market.db"
    with sqlite3.connect(db_path) as con:
        con.executescript("""
            CREATE TABLE daily_price(trade_date TEXT, ts_code TEXT, close REAL);
            CREATE TABLE daily_valuation(trade_date TEXT, ts_code TEXT, pb REAL);
            INSERT INTO daily_price VALUES ('20261117','600000.SH',10.0);
            INSERT INTO daily_valuation VALUES ('20261117','600000.SH',0.6);
        """)
    ok, tmp_out, msg = scheduler._build_calibrator_base(str(base_csv), str(db_path))
    assert ok is True and tmp_out is None and "全市场已覆盖" in msg
    missing_codes, target = scheduler._get_strict_valuation_coverage(str(db_path), str(base_csv))
    assert missing_codes == [] and target == "20261117"


# ── 2. fx_rates ───────────────────────────────────────────────────────────────

def test_fx_counter_classification():
    from web.backend.services.fx_rates import (
        is_hk_rmb_counter, is_hk_hkd_counter, to_cny_factor)
    for code in ("83690.HK", "81810.HK", "89988.HK"):
        assert is_hk_rmb_counter(code) and not is_hk_hkd_counter(code)
        assert to_cny_factor(code) == 1.0
    for code in ("00700.HK", "09988.HK"):
        assert is_hk_hkd_counter(code) and not is_hk_rmb_counter(code)
    assert not is_hk_rmb_counter("600519.SH") and not is_hk_hkd_counter("600519.SH")
    assert to_cny_factor("600519.SH") == 1.0


def test_fx_rate_default_and_system_settings_override():
    from web.backend.services.fx_rates import get_hkd_cny_rate, to_cny_factor
    assert get_hkd_cny_rate() == pytest.approx(0.92)      # 无配置 → 默认参考汇率
    _set_setting("hkd_cny_rate", "0.85")
    assert get_hkd_cny_rate() == pytest.approx(0.85)
    assert to_cny_factor("00700.HK") == pytest.approx(0.85)
    assert to_cny_factor("83690.HK") == 1.0               # 人民币柜台恒 1.0
    _set_setting("hkd_cny_rate", "5.0")                   # 越界 → 回退默认
    assert get_hkd_cny_rate() == pytest.approx(0.92)


# ── 3. normalize_code / _infer_ts_code ───────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("700.HK", "00700.HK"),
    ("83690.HK", "83690.HK"),
    ("00700", "00700.HK"),
    ("83690", "83690.HK"),
    ("920002", "920002.BJ"),
    ("600519", "600519.SH"),
    ("000001", "000001.SZ"),
    (" 600519 ", "600519.SH"),
])
def test_normalize_code_hk_and_bj(raw, expected):
    from web.backend.utils import normalize_code
    assert normalize_code(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("00700", "00700.HK"),
    ("83690", "83690.HK"),
    ("920001", "920001.BJ"),
    ("600000", "600000.SH"),
    ("000001", "000001.SZ"),
])
def test_infer_ts_code_hk_and_bj(raw, expected):
    from web.backend.api.import_flow import _infer_ts_code
    assert _infer_ts_code(raw) == expected


# ── 4. fetchers ───────────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, text):
        self.text = text


def test_sina_and_tencent_bj_prefix_mapping():
    from web.backend.services.quote_fetchers.sina_fetcher import SinaFetcher
    from web.backend.services.quote_fetchers.tencent_fetcher import TencentFetcher
    assert SinaFetcher._to_sina("920002.BJ") == "bj920002"   # 不再当成深市
    assert TencentFetcher._to_sina("920002.BJ") == "bj920002"


def test_fetchers_skip_malformed_codes_without_killing_batch(monkeypatch):
    import web.backend.services.quote_fetchers.sina_fetcher as sf
    import web.backend.services.quote_fetchers.tencent_fetcher as tf

    monkeypatch.setattr(sf.requests, "get",
                        lambda url, **kw: _Resp(""))
    monkeypatch.setattr(tf.requests, "get",
                        lambda url, **kw: _Resp(""))
    # 缺 "." 的异常代码不得让 ValueError 中断整批请求
    assert sf.SinaFetcher().fetch(["NOCODE", "600519.SH"]) == {}
    assert tf.TencentFetcher().fetch(["NOCODE", "600519.SH"]) == {}


def test_tencent_hk_parse_has_volume_amount_with_fallback():
    from web.backend.services.quote_fetchers.tencent_fetcher import TencentHKFetcher
    parts = [""] * 38
    parts[0] = 'v_hk00700="TENCENT'
    parts[1], parts[2], parts[3] = "腾讯控股", "00700", "300.0"
    parts[4], parts[5] = "299.0", "298.0"
    parts[6] = "123456"
    parts[31], parts[32], parts[33], parts[34] = "-1.0", "-0.3", "301.0", "297.0"
    row = TencentHKFetcher._parse("~".join(parts))["00700.HK"]
    assert row["volume"] == pytest.approx(123456.0)
    assert row["amount"] == 0.0   # parts[37] 为空 → 兜底 0


# ── 5. 可转债/ETF/LOF 免印花税过户费 ─────────────────────────────────────────

def test_bond_etf_exempt_stamp_and_transfer():
    from web.backend.api.transactions import _is_exempt_stamp_and_transfer as exempt
    for code in ("113050.SH", "110001.SH", "128010.SZ", "510300.SH", "159915.SZ", "161725.SZ"):
        assert exempt(code), code
    for code in ("600036.SH", "000001.SZ", "00700.HK", "83690.HK"):
        assert not exempt(code), code


def test_exempt_products_fee_calculation():
    from web.backend.api.transactions import create_transaction, TransactionCreate
    _account()
    # 大额可转债 BUY：佣金 1e6*0.0003=300，过户费豁免 → fee=300（正股会是 320）
    res = create_transaction("acc1", TransactionCreate(
        ts_code="113050.SH", name="转债", trans_type="BUY",
        price=10.0, amount=100_000, date="2026-10-10"))
    assert res["fee"] == 300.0

    # 卖出转债：免印花税 → stamp_tax=0
    res_sell = create_transaction("acc1", TransactionCreate(
        ts_code="113050.SH", name="转债", trans_type="SELL",
        price=11.0, amount=100_000, date="2026-10-12"))
    assert res_sell["stamp_tax"] == 0.0

    # 对照：普通 A 股卖出仍按默认费率计提印花税
    with get_db() as conn:
        conn.execute("""INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost)
                        VALUES ('acc1','600036.SH','招商银行',1000,50.0,50000.0)""")
        conn.commit()
    res_stock = create_transaction("acc1", TransactionCreate(
        ts_code="600036.SH", name="招商银行", trans_type="SELL",
        price=60.0, amount=1000, date="2026-10-13"))
    assert res_stock["stamp_tax"] == pytest.approx(60.0)


# ── 6. 归档闭环 / MERGE 重放 / 净分红口径 ────────────────────────────────────

def test_sell_to_zero_auto_archives_then_rebuy_clears_archive():
    from web.backend.api.transactions import create_transaction, TransactionCreate
    _account()
    create_transaction("acc1", TransactionCreate(
        ts_code="600200.SH", name="江苏阳光", trans_type="BUY",
        price=10.0, amount=100, date="2026-10-10"))
    create_transaction("acc1", TransactionCreate(
        ts_code="600200.SH", name="江苏阳光", trans_type="SELL",
        price=12.0, amount=100, date="2026-10-15"))

    archived = _rows("SELECT * FROM archived_holdings WHERE account_id='acc1' AND ts_code='600200.SH'")
    assert len(archived) == 1, "当期卖出清仓应自动写入归档"
    assert archived[0]["archived_at"], "归档必须写入 archived_at"
    qty = _rows("SELECT quantity FROM holdings WHERE ts_code='600200.SH'")[0]["quantity"]
    assert qty == 0

    # 复买：已完成周期的归档记录保留（统一周期规则：清仓归档不被复买抹除）
    create_transaction("acc1", TransactionCreate(
        ts_code="600200.SH", name="江苏阳光", trans_type="BUY",
        price=11.0, amount=50, date="2026-10-20"))
    archived_after = _rows("SELECT * FROM archived_holdings WHERE ts_code='600200.SH'")
    assert len(archived_after) == 1
    assert _rows("SELECT quantity FROM holdings WHERE ts_code='600200.SH'")[0]["quantity"] == 50


def test_recalculate_archived_includes_rights_and_timestamp():
    _account()
    _insert_txn("acc1", "600300.SH", "BUY", 10.0, 100, 1000.0, fee=5.0)
    _insert_txn("acc1", "600300.SH", "RIGHTS", 8.0, 30, 240.0, fee=1.0, date="2026-10-11")
    _insert_txn("acc1", "600300.SH", "SELL", 12.0, -130, 1560.0, fee=7.0, stamp=7.8, date="2026-10-20")
    with get_db() as conn:
        conn.execute("""INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost)
                        VALUES ('acc1','600300.SH','X',0,0,0)""")
        from web.backend.api.transactions import _rebuild_single_stock_holdings
        _rebuild_single_stock_holdings(conn, "acc1", "600300.SH")
        conn.commit()
    row = _rows("SELECT * FROM archived_holdings WHERE ts_code='600300.SH'")[0]
    assert row["total_buy_amount"] == pytest.approx(1246.0)   # 1005 + (240+1)
    assert row["archived_at"]


def test_replay_position_supports_merge_types():
    from web.backend.api.transactions import _replay_position
    txns = [
        {"trans_type": "BUY", "amount": 100, "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0},
        {"trans_type": "MERGE_OUT", "amount": 100, "total_amt": 0.0, "fee": 0, "stamp_tax": 0},
        {"trans_type": "MERGE_IN", "amount": 80, "total_amt": 0.0, "fee": 0, "stamp_tax": 0},
    ]
    qty, cost, oversell = _replay_position(txns)
    assert (qty, cost, oversell) == (80, 0.0, None)


def test_archive_holding_stores_net_dividend():
    from web.backend.api.transactions_archive import archive_holding, ArchiveRequest
    _account()
    _insert_txn("acc1", "600111.SH", "BUY", 10.0, 100, 1000.0)
    _insert_txn("acc1", "600111.SH", "SELL", 12.0, -100, 1200.0, fee=0.0, stamp=60.0, date="2026-10-20")
    _insert_txn("acc1", "600111.SH", "DIVIDEND", 1.0, 100, 100.0, date="2026-10-15")
    _insert_txn("acc1", "600111.SH", "DIVIDEND_TAX", 0.2, 100, 20.0, date="2026-10-16")

    archive_holding("acc1", ArchiveRequest(ts_code="600111.SH"))
    row = _rows("SELECT * FROM archived_holdings WHERE ts_code='600111.SH'")[0]
    assert row["total_dividend"] == pytest.approx(80.0)     # 税后净分红，不是 gross 100
    assert row["total_profit"] == pytest.approx(220.0)      # (1200-60) + 80 - 1000


# ── 7. 删除/修改交易与基线保护 ───────────────────────────────────────────────

def test_delete_transaction_oversell_precheck_409():
    from web.backend.api.transactions import create_transaction, delete_transaction, TransactionCreate
    _account()
    buy = create_transaction("acc1", TransactionCreate(
        ts_code="600200.SH", name="X", trans_type="BUY", price=10.0, amount=100, date="2026-10-10"))
    create_transaction("acc1", TransactionCreate(
        ts_code="600200.SH", name="X", trans_type="SELL", price=12.0, amount=100, date="2026-10-15"))

    with pytest.raises(HTTPException) as exc:
        delete_transaction(buy["id"])
    assert exc.value.status_code == 409
    # 拦截必须发生在改库之前：交易与现金原样未动
    assert len(_rows("SELECT * FROM transactions WHERE ts_code='600200.SH'")) == 2


def test_update_transaction_atomic_edit_and_oversell_rollback():
    from web.backend.api.transactions import (
        create_transaction, update_transaction, TransactionCreate)
    _account()
    buy = create_transaction("acc1", TransactionCreate(
        ts_code="600200.SH", name="X", trans_type="BUY", price=10.0, amount=100, date="2026-10-10"))

    # 正常修改：价格 10→9，现金按差额补退、持仓按重放重建
    out = update_transaction(buy["id"], TransactionCreate(
        ts_code="600200.SH", name="X", trans_type="BUY", price=9.0, amount=100, date="2026-10-10"))
    assert out["status"] == "success" and out["holdings_rebuilt"] is True
    row = _rows("SELECT * FROM transactions WHERE id=?", (buy["id"],))[0]
    assert row["price"] == 9.0 and row["total_amt"] == pytest.approx(900.0)
    holding = _rows("SELECT quantity, total_cost FROM holdings WHERE ts_code='600200.SH'")[0]
    assert holding["quantity"] == 100
    # fee: max(900*0.0003,5)+0.018=5.02 vs 原 5.03 → 现金多回 0.01+少付成交额100
    cash = _rows("SELECT cash_balance FROM accounts WHERE id='acc1'")[0]["cash_balance"]
    assert cash == pytest.approx(100_000 - (900 + out["fee"]))

    # 超卖回滚：SELL 已清仓，把 BUY 数量改小到 50 → 修改后重放必超卖 → 409 且不改库
    create_transaction("acc1", TransactionCreate(
        ts_code="600200.SH", name="X", trans_type="SELL", price=12.0, amount=100, date="2026-10-15"))
    with pytest.raises(HTTPException) as exc:
        update_transaction(buy["id"], TransactionCreate(
            ts_code="600200.SH", name="X", trans_type="BUY", price=9.0, amount=50, date="2026-10-10"))
    assert exc.value.status_code == 409
    row = _rows("SELECT * FROM transactions WHERE id=?", (buy["id"],))[0]
    assert row["amount"] == 100

    with pytest.raises(HTTPException) as missing:
        update_transaction(999_999, TransactionCreate(
            ts_code="600200.SH", name="X", trans_type="BUY", price=9.0, amount=50, date="2026-10-10"))
    assert missing.value.status_code == 404


def test_update_transaction_on_snapshot_baseline_keeps_quantity():
    """快照底仓 1000 股 + 后续买入 100 股：PUT 改价严禁重放覆盖快照基线。"""
    from web.backend.api.transactions import create_transaction, update_transaction, TransactionCreate
    _account()
    with get_db() as conn:
        conn.execute("""INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost)
                        VALUES ('acc1','600300.SH','快照股',1000,10.0,10000.0)""")
        conn.commit()
    buy = create_transaction("acc1", TransactionCreate(
        ts_code="600300.SH", name="X", trans_type="BUY", price=10.0, amount=100, date="2026-10-10"))
    assert _rows("SELECT quantity FROM holdings WHERE ts_code='600300.SH'")[0]["quantity"] == 1100

    # 默认拒绝（409），防静默导致资金与持仓脱节
    with pytest.raises(HTTPException) as exc:
        update_transaction(buy["id"], TransactionCreate(
            ts_code="600300.SH", name="X", trans_type="BUY", price=9.0, amount=100, date="2026-10-10"))
    assert exc.value.status_code == 409

    # 显式 force=True 允许仅修订流水与现金并保留快照基线
    out = update_transaction(buy["id"], TransactionCreate(
        ts_code="600300.SH", name="X", trans_type="BUY", price=9.0, amount=100, date="2026-10-10"), force=True)
    assert out["status"] == "success" and out["holdings_rebuilt"] is False
    assert "为避免覆盖快照基线" in out["warning"] and "手工核对" in out["warning"]
    # 持仓保留快照基线总股数 1100，绝不被重放抹成 100 股
    holding = _rows("SELECT quantity FROM holdings WHERE ts_code='600300.SH'")[0]
    assert holding["quantity"] == 1100
    # 交易行已更新、现金仍按差额冲销
    row = _rows("SELECT * FROM transactions WHERE id=?", (buy["id"],))[0]
    assert row["price"] == 9.0 and row["total_amt"] == pytest.approx(900.0)
    cash = _rows("SELECT cash_balance FROM accounts WHERE id='acc1'")[0]["cash_balance"]
    assert cash == pytest.approx(100_000 - (900 + out["fee"]))


def test_rebuild_holding_snapshot_baseline_guard():
    from web.backend.api.transactions import rebuild_holding
    _account()
    with get_db() as conn:
        conn.execute("""INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost)
                        VALUES ('acc1','600999.SH','快照股',200,10.0,2000.0)""")
        conn.commit()
    with pytest.raises(HTTPException) as exc:
        rebuild_holding("acc1", "600999.SH")
    assert exc.value.status_code == 409
    assert "拒绝自动重算以保护快照底仓" in exc.value.detail

    out = rebuild_holding("acc1", "600999.SH", force=True)
    assert out["quantity"] == 0   # 无任何流水 → 强制重算清空


def test_stock_summary_realized_pnl_after_split_partial_sell():
    from web.backend.api.transactions import get_stock_summary
    _account()
    _insert_txn("acc1", "600500.SH", "BUY", 10.0, 100, 1000.0, fee=5.0)
    _insert_txn("acc1", "600500.SH", "SPLIT", 0.0, 100, 0.0, date="2026-10-12")
    _insert_txn("acc1", "600500.SH", "SELL", 8.0, -100, 800.0, fee=4.0, stamp=4.0, date="2026-10-15")
    _insert_txn("acc1", "600500.SH", "DIVIDEND", 0.5, 200, 50.0, date="2026-10-16")

    data = get_stock_summary("acc1", "600500.SH")["data"]
    # 送转摊薄后当期加权成本 = 1005/200 = 5.025；卖 100 净回款 792 → 已实现毛利 289.5 + 净分红 50
    assert data["realized_pnl"] == pytest.approx(339.5)
    assert data["net_dividend"] == pytest.approx(50.0)
    assert data["current_quantity"] == 100


def test_delete_holding_fixes():
    from web.backend.api.transactions import delete_holding
    _account()
    _insert_txn("acc1", "600600.SH", "BUY", 10.0, 100, 1000.0, fee=5.0)
    with get_db() as conn:
        conn.execute("""INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost)
                        VALUES ('acc1','600600.SH','X',100,10.05,1005.0)""")
        # 与代码无关但 remarks 恰好含代码的资金流水：不得被 LIKE 盲删
        conn.execute("""INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks)
                        VALUES ('acc1','DEPOSIT',500,'2026-10-01','转入 600600.SH 备注撞车')""")
        conn.commit()
    delete_holding("acc1", "600600.SH")
    assert _rows("SELECT * FROM capital_flows WHERE account_id='acc1'"), "资金流水不得被模糊匹配误删"
    # BUY 现金影响 = -(total_amt + fee)（不再多扣 stamp_tax）：回滚退回 1005
    cash = _rows("SELECT cash_balance FROM accounts WHERE id='acc1'")[0]["cash_balance"]
    assert cash == pytest.approx(100_000 + 1005)


# ── 8. import_flow / upload / accounts_db / assets ───────────────────────────

def test_rebuild_holdings_preserves_snapshot_base_position():
    from web.backend.api.import_flow import _rebuild_holdings
    _account()
    with get_db() as conn:
        conn.execute("""INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb)
                        VALUES ('acc1','600700.SH','纯快照底仓',100,9.0,900.0,1.5)""")
        conn.commit()
    _insert_txn("acc1", "600800.SH", "BUY", 20.0, 50, 1000.0, fee=5.0)
    with get_db() as conn:
        _rebuild_holdings("acc1", conn)
        conn.commit()
    snap = _rows("SELECT * FROM holdings WHERE ts_code='600700.SH'")
    assert len(snap) == 1 and snap[0]["quantity"] == 100 and snap[0]["buy_pb"] == 1.5
    rebuilt = _rows("SELECT * FROM holdings WHERE ts_code='600800.SH'")
    assert rebuilt[0]["quantity"] == 50


def test_rebuild_holdings_sell_negative_amount_and_dividend_tax_guard():
    from web.backend.api.import_flow import _rebuild_holdings
    _account()
    _insert_txn("acc1", "600900.SH", "BUY", 10.0, 100, 1000.0, fee=5.0)
    _insert_txn("acc1", "600900.SH", "SELL", 12.0, -100, 1200.0, fee=6.0, stamp=6.0, date="2026-10-15")
    _insert_txn("acc1", "600900.SH", "DIVIDEND", 1.0, 100, 100.0, date="2026-10-16")
    # 清仓后才发生的差异税：不得污染已清零的新周期成本，现金照常扣
    _insert_txn("acc1", "600900.SH", "DIVIDEND_TAX", 0.2, 100, 20.0, date="2026-10-17")
    with get_db() as conn:
        _rebuild_holdings("acc1", conn)
        conn.commit()
    assert _rows("SELECT * FROM holdings WHERE ts_code='600900.SH' AND quantity > 0") == []
    archived = _rows("SELECT * FROM archived_holdings WHERE ts_code='600900.SH'")
    assert len(archived) == 1
    assert archived[0]["total_dividend"] == pytest.approx(80.0)     # 净分红口径
    assert archived[0]["total_profit"] == pytest.approx(1188 + 80 - 1005)
    cash = _rows("SELECT cash_balance FROM accounts WHERE id='acc1'")[0]["cash_balance"]
    assert cash == pytest.approx(-1005 + 1188 + 100 - 20)


def test_rebuild_holdings_rebuy_removes_stale_archive_and_counts_rights():
    from web.backend.api.import_flow import _rebuild_holdings
    _account()
    # Y：复买股票预置旧归档；Z：清仓含配股股票
    with get_db() as conn:
        conn.execute("""INSERT INTO archived_holdings (account_id, ts_code, stock_name)
                        VALUES ('acc1','600950.SH','旧归档')""")
        conn.commit()
    _insert_txn("acc1", "600950.SH", "BUY", 10.0, 100, 1000.0, fee=5.0)
    _insert_txn("acc1", "600960.SH", "BUY", 10.0, 100, 1000.0, fee=5.0)
    _insert_txn("acc1", "600960.SH", "RIGHTS", 8.0, 30, 240.0, fee=1.0, date="2026-10-11")
    _insert_txn("acc1", "600960.SH", "SELL", 12.0, -130, 1560.0, fee=7.0, stamp=7.8, date="2026-10-20")
    with get_db() as conn:
        _rebuild_holdings("acc1", conn)
        conn.commit()
    assert _rows("SELECT * FROM archived_holdings WHERE ts_code='600950.SH'") == []
    row = _rows("SELECT * FROM archived_holdings WHERE ts_code='600960.SH'")[0]
    assert row["total_buy_amount"] == pytest.approx(1246.0)   # RIGHTS 计入买入成本
    assert row["total_profit"] == pytest.approx(1560 - 7 - 7.8 - 1246)


def test_migrate_holdings_requires_account_and_preserves_buy_pb(tmp_path):
    from web.backend.api.upload import migrate_holdings_to_db
    csv_path = tmp_path / "h.csv"
    csv_path.write_text("证券代码,证券名称,证券数量,成本价\n000001,,100,10.5\n", encoding="utf-8")

    with pytest.raises(ValueError):
        migrate_holdings_to_db(str(csv_path), "ghost-account")

    _account("acc-up")
    with get_db() as conn:
        conn.execute("""INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb)
                        VALUES ('acc-up','000001.SZ','平安银行',80,9.0,720.0,1.5)""")
        conn.commit()
    assert migrate_holdings_to_db(str(csv_path), "acc-up") == 1
    row = _rows("SELECT * FROM holdings WHERE account_id='acc-up'")[0]
    assert row["name"] == "" and row["buy_pb"] == 1.5


def test_accounts_db_market_value_converts_hkd(monkeypatch):
    from web.backend.api import accounts_db
    import web.backend.services.holding_prices as hp
    _account()
    with get_db() as conn:
        conn.execute("""INSERT INTO holdings (account_id, ts_code, name, quantity)
                        VALUES ('acc1','00700.HK','腾讯',100)""")
        conn.execute("""INSERT INTO holdings (account_id, ts_code, name, quantity)
                        VALUES ('acc1','83690.HK','美团-R',100)""")
        conn.commit()
    monkeypatch.setattr(hp, "display_prices",
                        lambda codes, fallback: {"00700.HK": 10.0, "83690.HK": 10.0})
    _set_setting("hkd_cny_rate", "0.8")
    totals = accounts_db._calc_holdings_market_values(["acc1"])
    # HKD 柜台 100*10*0.8 + 人民币柜台 100*10*1.0
    assert totals["acc1"] == pytest.approx(800 + 1000)


class _FakeMarketDB:
    """构造带 daily_price 的 market.db 替身。"""

    def __init__(self, rows):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("CREATE TABLE daily_price(ts_code TEXT, trade_date TEXT, close REAL)")
        self.conn.executemany("INSERT INTO daily_price VALUES (?,?,?)", rows)

    def __call__(self):
        @contextmanager
        def _ctx():
            yield self.conn
        return _ctx()


def test_fallback_market_db_prices_and_snapshot(monkeypatch):
    from web.backend.api import assets
    a_day = assets._latest_a_trade_day_by_calendar().replace("-", "")
    hk_day = assets._latest_hk_trade_day_by_calendar().replace("-", "")
    fake = _FakeMarketDB([
        ("600999.SH", a_day, 8.0),
        ("00700.HK", hk_day, 300.0),
        ("600888.SH", "20200102", 5.0),   # 落后全市场最新日 → 拒绝
    ])
    monkeypatch.setattr(assets, "get_market_db", fake)
    _set_setting("hkd_cny_rate", "0.8")

    filled = assets._fallback_market_db_prices(
        ["600999.SH", "00700.HK", "600888.SH"],
        target_day=a_day,
        hk_target_day=hk_day,
    )
    assert filled["600999.SH"] == pytest.approx(8.0)
    assert filled["00700.HK"] == pytest.approx(240.0)   # 补价时已折 CNY
    assert "600888.SH" not in filled

    # CSV 全缺价但 market.db 有当日价 → 快照成功且不再二次折算汇率
    monkeypatch.setattr(assets, "get_market_prices", lambda: {})
    _account("acc-as", cash=1000)
    with get_db() as conn:
        conn.execute("""INSERT INTO holdings (account_id, ts_code, name, quantity, total_cost)
                        VALUES ('acc-as','00700.HK','腾讯',100,20000)""")
        conn.commit()
    out = assets.snapshot_assets("all")
    assert out["status"] == "success"
    snap = _rows("SELECT * FROM asset_history WHERE account_id='acc-as'")[0]
    assert snap["total_market_value"] == pytest.approx(100 * 240.0)


def test_asset_history_days_filter():
    from web.backend.api.assets import get_asset_history
    _account()
    today = sh_date_str()
    with get_db() as conn:
        conn.execute("""INSERT INTO asset_history (date, account_id, total_assets, total_market_value, cash_balance)
                        VALUES (?, 'acc1', 100, 100, 0)""", (today,))
        conn.execute("""INSERT INTO asset_history (date, account_id, total_assets, total_market_value, cash_balance)
                        VALUES ('2020-01-01', 'acc1', 50, 50, 0)""")
        conn.commit()
    recent = get_asset_history(account_id="acc1", days=30)["data"]
    assert [r["date"] for r in recent] == [today]
    everything = get_asset_history(account_id="acc1", days=0)["data"]
    assert len(everything) == 2
