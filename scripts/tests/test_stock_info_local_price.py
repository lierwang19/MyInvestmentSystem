"""get_stock_info 现价来源回归测试。

未配置 Tushare Token 时不得直接返回 price=0（曾导致详情弹窗现价 ¥0、
浮动盈亏 = -total_cost）：本地 daily_price + 实时行情服务优先，
仅当两者都无价且配了 Token 才回退 pro.daily。
"""
from contextlib import contextmanager

import pandas as pd

from web.backend.api import market
from web.backend.services import production_market

_CACHED = {'600000.SH': {'ts_code': '600000.SH', 'name': '浦发银行', 'industry': '银行'}}


@contextmanager
def _fake_market_db(row):
    class Result:
        def fetchone(self_inner):
            return row

    class Conn:
        def execute(self, sql, params=()):
            return Result()

    yield Conn()


def _stub_common(monkeypatch, live):
    monkeypatch.setitem(market.STOCK_CACHE, 'map', dict(_CACHED))
    monkeypatch.setattr(production_market, 'enabled', lambda: False)
    monkeypatch.setattr('web.backend.services.holding_prices.live_prices',
                        lambda codes: dict(live))


def test_local_close_used_when_no_tushare_token(monkeypatch):
    _stub_common(monkeypatch, {})
    monkeypatch.setattr(market, 'get_market_db', lambda: _fake_market_db({'close': 10.5}))
    monkeypatch.setattr(market, '_init_ts', lambda: False)

    class NoPro:
        def daily(self, **kwargs):
            raise AssertionError('本地已有价格时不得调用 Tushare')

    monkeypatch.setattr(market.ts, 'pro_api', lambda **kwargs: NoPro())

    result = market.get_stock_info('600000.SH')
    assert result['status'] == 'success'
    assert result['data']['price'] == 10.5


def test_live_quote_preferred_over_local_close(monkeypatch):
    _stub_common(monkeypatch, {'600000.SH': {'price': 12}})
    monkeypatch.setattr(market, 'get_market_db', lambda: _fake_market_db({'close': 10.5}))
    monkeypatch.setattr(market, '_init_ts', lambda: False)

    result = market.get_stock_info('600000.SH')
    assert result['data']['price'] == 12


def test_falls_back_to_tushare_only_when_local_and_live_empty(monkeypatch):
    _stub_common(monkeypatch, {})
    monkeypatch.setattr(market, 'get_market_db', lambda: _fake_market_db(None))
    calls = {'daily': 0}

    class DummyPro:
        def daily(self, **kwargs):
            calls['daily'] += 1
            return pd.DataFrame([{'close': 9.9}])

    monkeypatch.setattr(market, '_init_ts', lambda: True)
    monkeypatch.setattr(market.ts, 'pro_api', lambda **kwargs: DummyPro())

    result = market.get_stock_info('600000.SH')
    assert result['data']['price'] == 9.9
    assert calls['daily'] == 1


def test_zero_price_without_token_does_not_call_tushare(monkeypatch):
    _stub_common(monkeypatch, {})
    monkeypatch.setattr(market, 'get_market_db', lambda: _fake_market_db(None))
    monkeypatch.setattr(market, '_init_ts', lambda: False)

    class NoPro:
        def daily(self, **kwargs):
            raise AssertionError('未配置 Token 时不得调用 Tushare')

    monkeypatch.setattr(market.ts, 'pro_api', lambda **kwargs: NoPro())

    result = market.get_stock_info('600000.SH')
    assert result['status'] == 'success'
    assert result['data']['price'] == 0.0
