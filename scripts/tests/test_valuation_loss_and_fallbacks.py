# -*- coding: utf-8 -*-
"""亏损识别、停牌回退与港股行情兜底回归测试。

覆盖：
- TencentHKFetcher._parse 解析腾讯港股 pb / pe_ttm（57 优先、39 静态 PE 回退、负值保留）
- _load_market_data_from_db 停牌股 pe_status='no_trade' 回退最近一条 verified / not_applicable
- _load_market_data_from_db 港股 .HK（含 WR 人民币柜台双代码缓存）用实时行情兜底 pb / pe_ttm
- analyze_holdings 亏损标记 pe_is_loss → PE胜算固定 0.50 防倒挂
"""
import sqlite3
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import pandas as pd
import pytest
import yaml

import build_portfolio
from web.backend.api import analysis
from web.backend.services.quote_fetchers.tencent_fetcher import TencentHKFetcher


@pytest.mark.parametrize('ignore_if_le_zero', [True, False])
def test_batch_scoring_distinguishes_loss_from_missing_pe(tmp_path, monkeypatch, ignore_if_le_zero):
    from scripts.scoring import scoring, score_universe

    codes = ['600001.SH', '600002.SH', '600003.SH', '600004.SH', '600005.SH']
    base = tmp_path / 'base.csv'
    enriched = tmp_path / 'enriched.csv'
    pd.DataFrame(dict(ts_code=codes, name=['测试'] * 5, tdx_l1=['银行'] * 5,
                      tdx_l2=['银行'] * 5)).to_csv(base, index=False)
    pd.DataFrame(dict(ts_code=codes, pb=[0.8] * 5, pe_ttm=[-12.5, 0, None, None, 6],
                      pe_is_loss=[False, False, True, False, False],
                      rise_from_1y_low_pct=[1] * 5)).to_csv(enriched, index=False)
    cfg = dict(
        universe=dict(base_file=str(base), enriched_file=str(enriched)),
        positives=dict(
            weights=dict(pb=.4, pe_ttm=.4, distance_from_1y_low=.2),
            pb=dict(field='pb', anchor_default=1, tiers=[dict(delta=0, score=100), {'else': 25}]),
            pe_ttm=dict(field='pe_ttm', anchor_default=8, ignore_if_le_zero=ignore_if_le_zero,
                        tiers=[dict(delta=0, score=100), {'else': 25}]),
            distance_from_1y_low=dict(field='rise_from_1y_low_pct', buckets=[dict(max=3, score=100), {'else': 25}]),
        ),
        outputs=dict(file_scored='scored.csv', file_three_pos='three.csv', file_rejected='rejected.csv'),
    )
    config = tmp_path / 'scoring.yaml'
    config.write_text(yaml.safe_dump(cfg), encoding='utf-8')
    result = scoring.run_scoring(str(config), str(base), str(enriched),
                                 str(tmp_path / 'missing.db'), min_score=0, write_csv=False)
    rows = {row['ts_code']: row for row in result['data']}
    for code in codes[:3]:
        assert rows[code]['pe_score'] == 0
        assert rows[code]['score'] == 60
    assert codes[3] not in rows  # 真正缺失 PE，仍不可作为完整估值进入优选池。
    assert rows[codes[4]]['pe_score'] == 100
    assert rows[codes[4]]['score'] == 100

    monkeypatch.setattr('sys.argv', ['score_universe.py', '--config', str(config)])
    score_universe.main()
    cli_rows = pd.read_csv(tmp_path / 'scored.csv').set_index('ts_code')
    for code in codes[:3]:
        assert cli_rows.loc[code, 'pe_score'] == 0
        assert cli_rows.loc[code, 'total_score'] == 60
    # 与生产准入一致：真正缺失 PE 的标的不得进入候选池，仅落入 rejected 且保留 pe_score=NaN。
    assert codes[3] not in cli_rows.index
    rej_rows = pd.read_csv(tmp_path / 'rejected.csv').set_index('ts_code')
    assert pd.isna(rej_rows.loc[codes[3], 'pe_score'])
    assert cli_rows.loc[codes[4], 'total_score'] == 100


def test_valuation_export_preserves_loss_when_pe_value_is_unavailable(tmp_path):
    import csv
    from unittest.mock import MagicMock
    from web.backend.services import valuation_export

    base = tmp_path / 'base.csv'
    base.write_text('ts_code,name\n600001.SH,亏损\n600002.SH,待补齐\n', encoding='utf-8')
    database = tmp_path / 'market.db'
    sqlite3.connect(database).close()
    output = tmp_path / 'enriched.csv'
    results = {'600001.SH': dict(pe_ttm=None, pe_status='not_applicable'),
               '600002.SH': dict(pe_ttm=None, pe_status='pending_capital_validation')}
    with patch.object(valuation_export.production_market, 'as_of_day', return_value='2026-11-18'), \
         patch.object(valuation_export.valuation, 'snapshot', return_value=dict(prices={})), \
         patch.object(valuation_export.valuation, 'results', return_value=results), \
         patch.object(valuation_export, 'LocalRepository', return_value=MagicMock()):
        valuation_export.export(base, database, output, include_lows=False)
    with output.open(encoding='utf-8-sig') as stream:
        rows = list(csv.DictReader(stream))
    assert rows[0]['pe_is_loss'] == 'True'
    assert rows[1]['pe_is_loss'] == 'False'


@pytest.mark.parametrize('pe,loss,expected', [(None, True, .725), (6, True, .725), (None, False, .95)])
def test_portfolio_preserves_exported_loss_marker(tmp_path, pe, loss, expected):
    from scripts.scoring.build_portfolio import generate_portfolio

    config = tmp_path / 'scoring.yaml'
    config.write_text(yaml.safe_dump(dict(positives=dict(pb=dict(anchor_default=1)))), encoding='utf-8')
    enriched = tmp_path / 'enriched.csv'
    pd.DataFrame([dict(ts_code='600001.SH', name='测试', tdx_l1='银行', pb=.8,
                       pe_ttm=pe, pe_is_loss=loss)]).to_csv(enriched, index=False)
    row = generate_portfolio(100000, .03, str(config), str(enriched)).iloc[0]
    assert row['win_prob'] == expected


def _pos_cfg():
    return analysis._get_scoring_config().get('positives', {})


def _hk_line(pe_ttm=None, static_pe=None, pb=None):
    """构造一行腾讯港股响应（v_hk09988=...），仅 price 必填，其余按被测字段填充。"""
    parts = [''] * 60
    parts[0] = 'v_hk09988="RT|阿里巴巴-W'
    parts[1], parts[2], parts[3] = '阿里巴巴-W', '09988', '120.0'
    for index, value in ((39, static_pe), (57, pe_ttm), (58, pb)):
        if value is not None:
            parts[index] = str(value)
    return '~'.join(parts) + '";'


class TencentHkQuoteValuationTests(unittest.TestCase):
    """项3：腾讯港股响应解析出 pb 与正/负 pe_ttm，不影响原有价格字段。"""

    def test_parses_pb_and_positive_pe_ttm(self):
        row = TencentHKFetcher._parse(_hk_line(pe_ttm=21.5, static_pe=30.0, pb=2.4))['09988.HK']
        self.assertEqual(row['pe_ttm'], 21.5)   # 57 PE_TTM 优先于 39 静态 PE
        self.assertEqual(row['pb'], 2.4)
        self.assertEqual(row['price'], 120.0)   # 原有价格字段不受影响

    def test_keeps_negative_pe_ttm_for_loss_detection(self):
        row = TencentHKFetcher._parse(_hk_line(pe_ttm=-9.22, static_pe=15.0, pb=3.1))['09988.HK']
        self.assertEqual(row['pe_ttm'], -9.22)  # 美团式亏损负 PE 必须保留，供 pe_is_loss 识别

    def test_falls_back_to_static_pe_when_pe_ttm_missing_or_zero(self):
        row = TencentHKFetcher._parse(_hk_line(pe_ttm=None, static_pe=18.0, pb=1.5))['09988.HK']
        self.assertEqual(row['pe_ttm'], 18.0)
        row = TencentHKFetcher._parse(_hk_line(pe_ttm=0, static_pe=-6.0, pb=1.5))['09988.HK']
        self.assertEqual(row['pe_ttm'], -6.0)   # 57 为 0 → 回退 39，负值仍保留

    def test_invalid_or_nonpositive_values_become_none(self):
        row = TencentHKFetcher._parse(_hk_line(pe_ttm='N/A', static_pe=None, pb=0))['09988.HK']
        self.assertIsNone(row['pe_ttm'])
        self.assertIsNone(row['pb'])            # PB<=0（负资产/缺失）不进入估值兜底


class SuspendedValuationFallbackTests(unittest.TestCase):
    """项2：停牌股 pe_status='no_trade' 回退最近一条 verified / not_applicable 记录。"""

    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        # 与生产 get_market_db() 一致：row_factory=Row（results()/dict(prev) 依赖具名列）。
        # loader 内部仍会再设一次 Row，但测试夹具不应依赖被测代码的副作用。
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("CREATE TABLE daily_price (ts_code TEXT, trade_date TEXT, open REAL,"
                          " high REAL, low REAL, close REAL, vol REAL, amount REAL)")
        self.conn.execute("CREATE TABLE market_valuation (ts_code TEXT, trade_date TEXT, close REAL,"
                          " pb REAL, pe_ttm REAL, pb_candidate REAL, pe_candidate REAL,"
                          " pb_status TEXT, pe_status TEXT, input_signature TEXT, details TEXT,"
                          " calculated_at TEXT)")
        # 更旧的一条不应被选中（验证 ORDER BY trade_date DESC LIMIT 1）
        self.conn.execute("INSERT INTO market_valuation(ts_code,trade_date,close,pe_ttm,pb_status,pe_status,details)"
                          " VALUES('600567.SH','2026-10-30',2.8,9.0,'verified','verified','{}')")
        self.conn.commit()

    def tearDown(self):
        # 跨测试隔离：本文件其他用例可能残留全局服务状态，防止串扰
        analysis._HOLDINGS_RESPONSE_CACHE.clear()
        from web.backend.api import quotes as quotes_api
        quotes_api._quote_cache.clear()
        self.conn.close()

    def _load(self, valuation_row, market_rows):
        # 停牌日 no_trade 行（close=3.0）：不应被回退查询选中，但会进入 daily_price/
        # daily_valuation 兜底候选表。DELETE+INSERT 保证 _load 幂等——analyze_holdings
        # 缓存命中时会对同一账户重复调用 loader，重复 INSERT 会让兜底看到多行。
        self.conn.execute("DELETE FROM market_valuation WHERE trade_date='2026-11-18'")
        self.conn.execute("INSERT INTO market_valuation(ts_code,trade_date,close,pb,pe_ttm,pb_status,pe_status,details)"
                          " VALUES('600567.SH','2026-11-18',3.0,NULL,NULL,'no_trade','no_trade','{}')")
        for row in market_rows:
            self.conn.execute("INSERT INTO market_valuation(ts_code,trade_date,close,pe_ttm,pb_status,pe_status,details)"
                              " VALUES(?,?,?,?,?,?,?)", row)
        self.conn.commit()

        @contextmanager
        def market_db():
            yield self.conn

        with patch('web.backend.database.get_market_db', market_db), \
             patch.object(analysis, '_get_industry_base_map', return_value={}), \
             patch('web.backend.services.production_market.policy',
                   return_value={'canonical_valuation': True, 'enabled': False}), \
             patch('web.backend.services.production_market.enabled', return_value=False), \
             patch('web.backend.services.production_market.as_of_day', return_value='2026-11-18'), \
             patch('web.backend.services.valuation_data.results', side_effect=lambda conn, codes, day: {
                 c: valuation_row for c in codes if c == '600567.SH'}), \
             patch('web.backend.services.current_pb.financials', return_value={}), \
             patch('web.backend.services.holding_prices.live_prices',
                   return_value={'600567.SH': {'price': 3.0}}):
            return analysis._load_market_data_from_db(['600567.SH']).iloc[0]

    def _no_trade_row(self):
        return {'ts_code': '600567.SH', 'trade_date': '2026-11-18', 'close': None, 'pb': None,
                'pe_ttm': None, 'pb_status': 'no_trade', 'pe_status': 'no_trade',
                'details': {'price_date': '2026-11-18'}}

    def test_no_trade_falls_back_to_latest_verified_pe(self):
        row = self._load(self._no_trade_row(), [
            ('600567.SH', '2026-11-14', 3.0, 12.5, 'verified', 'verified', '{}'),
        ])
        self.assertAlmostEqual(row['pe_ttm'], 12.5)   # 停牌期间价格不变：12.5*3.0/3.0
        self.assertIsNone(row['pe_warning'])          # 有效估值回填，不再报 no_trade

    def test_no_trade_falls_back_to_latest_not_applicable_as_loss(self):
        # 600567.SH 山鹰国际式亏损停牌：not_applicable → pe_warning='not_applicable'
        row = self._load(self._no_trade_row(), [
            ('600567.SH', '2026-11-14', None, None, 'verified', 'not_applicable', '{}'),
        ])
        self.assertIsNone(row['pe_ttm'])
        self.assertEqual(row['pe_warning'], 'not_applicable')  # 自动触发 pe_is_loss，不再误给高胜算

    def test_negative_suspended_pe_scales_by_current_price(self):
        row = self._load(self._no_trade_row(), [
            ('600567.SH', '2026-11-14', 1.5, -10, 'verified', 'not_applicable', '{}'),
        ])
        self.assertEqual(row['pe_ttm'], -20)
        self.assertEqual(row['pe_warning'], 'not_applicable')

    def test_suspended_pe_without_valid_price_basis_is_not_displayed(self):
        row = self._load(self._no_trade_row(), [
            ('600567.SH', '2026-11-14', None, -10, 'verified', 'not_applicable', '{}'),
        ])
        self.assertIsNone(row['pe_ttm'])
        self.assertEqual(row['pe_warning'], 'not_applicable')

    def test_new_loss_report_does_not_reuse_old_profitable_pe(self):
        value = self._no_trade_row()
        value['details'].update(period_end='2026-09-30', parent_profit_ttm=-1)
        row = self._load(value, [
            ('600567.SH', '2026-11-14', 3.0, 12.5, 'verified', 'verified',
             '{"period_end":"2026-06-30","parent_profit_ttm":1}'),
        ])
        self.assertIsNone(row['pe_ttm'])
        self.assertEqual(row['pe_warning'], 'not_applicable')

    def test_future_valuation_cannot_supply_suspended_pe(self):
        row = self._load(self._no_trade_row(), [
            ('600567.SH', '2026-11-14', 3.0, -10, 'verified', 'not_applicable', '{}'),
            ('600567.SH', '2026-11-19', 3.0, 20, 'verified', 'verified', '{}'),
        ])
        self.assertEqual(row['pe_ttm'], -10)
        self.assertEqual(row['pe_warning'], 'not_applicable')

    def test_missing_daily_result_keeps_pending_calculation(self):
        # 当日结果缺失（results() 签名不匹配/未计算）：回退查询无 verified/not_applicable
        # 历史可取，维持原口径 pe_warning='pending_calculation'，不误标亏损、win_prob 回退纯 PB。
        row = self._load({}, [])
        self.assertEqual(row['pe_warning'], 'pending_calculation')


class HkQuoteValuationFallbackTests(unittest.TestCase):
    """项3：.HK 无本地估值时用腾讯实时行情 pb / pe_ttm 兜底（含 WR 双代码）。"""

    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("CREATE TABLE daily_price (ts_code TEXT, trade_date TEXT, open REAL,"
                          " high REAL, low REAL, close REAL, vol REAL, amount REAL)")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def _load(self, quotes):
        @contextmanager
        def market_db():
            yield self.conn

        with patch('web.backend.database.get_market_db', market_db), \
             patch.object(analysis, '_get_industry_base_map', return_value={}), \
             patch('web.backend.services.production_market.policy', return_value={}), \
             patch('web.backend.services.production_market.enabled', return_value=False), \
             patch('web.backend.services.current_pb.financials', return_value={}), \
             patch('web.backend.services.holding_prices.live_prices', return_value=quotes):
            return analysis._load_market_data_from_db(['81810.HK']).iloc[0]

    def test_wr_hk_code_falls_back_to_underlying_quote_pb_and_negative_pe(self):
        # 81810.HK（人民币柜台）直查无 pb/pe，借用解析后 01810.HK 缓存；负 PE 保留为亏损标记
        row = self._load({'81810.HK': {'price': 9.5},
                          '01810.HK': {'price': 10.0, 'pb': 1.32, 'pe_ttm': -9.22}})
        self.assertAlmostEqual(row['pb'], 1.32)
        self.assertEqual(row['pb_source'], 'tencent_hk_quote')
        self.assertEqual(row['pe_ttm'], -9.22)

    def test_direct_wr_quote_preferred_over_underlying(self):
        row = self._load({'81810.HK': {'price': 9.5, 'pb': 1.4, 'pe_ttm': 20.0},
                          '01810.HK': {'price': 10.0, 'pb': 1.32, 'pe_ttm': -9.22}})
        self.assertAlmostEqual(row['pb'], 1.4)    # 原代码直查优先
        self.assertEqual(row['pe_ttm'], 20.0)

    def test_quote_without_pb_pe_keeps_missing(self):
        row = self._load({'81810.HK': {'price': 9.5}})   # sina 等备用源无 pb/pe_ttm 字段
        self.assertIsNone(row['pb'])
        self.assertIsNone(row['pe_ttm'])
        self.assertIsNone(row['pb_source'])


class AnalyzeHoldingsLossFlagTests(unittest.TestCase):
    """项1：analyze_holdings 对 not_applicable（亏损）输出 pe_is_loss 且 PE胜算固定 0.50。"""

    def setUp(self):
        from scripts.tests.test_accounts_db_performance import _init_user_db
        self.pb_policy = patch('web.backend.services.current_pb.policy', return_value=dict(enabled=False))
        self.pb_policy.start()
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        _init_user_db(self.conn)
        self.conn.execute("INSERT INTO accounts(id,name,cash_balance) VALUES('loss','loss',0)")
        self.conn.execute("INSERT INTO holdings(account_id,ts_code,name,quantity,cost_price,total_cost)"
                          " VALUES('loss','600567.SH','山鹰国际',100,3,300)")
        self.conn.commit()

    def tearDown(self):
        self.pb_policy.stop()
        self.conn.close()
        analysis._HOLDINGS_RESPONSE_CACHE.clear()

    def _analyze(self, valuation_row):
        @contextmanager
        def user_db():
            yield self.conn

        # 与生产一致：market.db 存在（停牌日 close=3.0），unified 块才能读到 canonical 估值
        mconn = sqlite3.connect(':memory:')
        mconn.row_factory = sqlite3.Row
        mconn.execute("CREATE TABLE daily_price (ts_code TEXT, trade_date TEXT, open REAL,"
                      " high REAL, low REAL, close REAL, vol REAL, amount REAL)")
        mconn.execute("INSERT INTO daily_price VALUES('600567.SH','2026-11-18',3.0,3.0,3.0,3.0,100,300)")
        mconn.commit()

        @contextmanager
        def market_db():
            yield mconn

        from web.backend.services.production_market import sh_now
        stamp = sh_now().strftime('%Y%m%d%H%M%S')
        # current_pb 财报口径提供 PB；canonical 估值行提供 PE 状态。
        finance = {'600567.SH': dict(pb_source='tdx_financial_current', pb_bvps=3.75,
                                     pb_period_end='2026-06-30', pb_announce_date='2026-08-20')}
        quote = {'600567.SH': dict(price=3.0, pb_reference=0.8, source='tencent_a', quote_time=stamp)}
        # 缓存键含 market.db mtime；tmp_path 下文件不存在会被排除，可能跨测试碰撞，强制绕过
        analysis._HOLDINGS_RESPONSE_CACHE.clear()
        with patch('web.backend.database.get_db', user_db), \
             patch('web.backend.database.get_market_db', market_db), \
             patch.object(analysis, '_get_industry_base_map',
                          return_value={'600567.SH': dict(tdx_l1='原材料', tdx_l2='造纸', anchor_industry='造纸')}), \
             patch('web.backend.services.production_market.policy',
                   return_value={'canonical_valuation': True, 'enabled': False}), \
             patch('web.backend.services.production_market.cache_token',
                   return_value=('test-token',)), \
             patch('web.backend.services.production_market.enabled', return_value=False), \
             patch('web.backend.services.production_market.as_of_day', return_value='2026-11-18'), \
             patch('web.backend.services.valuation_data.results', side_effect=lambda conn, codes, day: {
                 c: valuation_row for c in codes if c == '600567.SH'}), \
             patch('web.backend.services.current_pb.financials', return_value=finance), \
             patch('web.backend.services.holding_prices.live_prices', return_value=quote):
            return analysis.analyze_holdings('loss')['holdings'][0]

    def test_loss_flag_forces_half_pe_win_prob(self):
        # scoring.yaml 锚点：造纸 pb_low=0.6。pb=3/3.75=0.8 → PB胜算 (0.95+0.65)/2=0.80；
        # 亏损 PE胜算固定 0.50 → P=(0.80+0.50)/2=0.65，不得回退纯 PB（0.80）虚高
        item = self._analyze({'ts_code': '600567.SH', 'trade_date': '2026-11-18', 'close': 3.0,
                              'pb': 0.8, 'pe_ttm': None, 'pb_status': 'verified',
                              'pe_status': 'not_applicable',
                              'details': {'period_end': '2026-06-30'}})
        self.assertTrue(item['pe_is_loss'])
        self.assertEqual(item['win_prob_pe'], 0.50)
        # 锚点以 loader 返回值为准（防 scoring.yaml 漂移），P=(PB胜算+0.50)/2 恒成立
        anchor = item['anchor_pb']
        self.assertAlmostEqual(anchor, build_portfolio.get_anchor('造纸', _pos_cfg()))
        expected_pb_prob = round(build_portfolio._calc_metric_prob(item['pb'], anchor, anchor * 2.5), 4)
        self.assertEqual(item['win_prob_pb'], expected_pb_prob)
        self.assertAlmostEqual(item['win_prob'], (expected_pb_prob + 0.50) / 2.0)
        self.assertLess(item['win_prob'], expected_pb_prob)   # 亏损标记拉低胜算，不回退纯 PB
        self.assertIsNone(item['pe'])   # 无具体负 PE 值时保持 None

    def test_negative_pe_value_is_displayed_while_forcing_loss_score_and_win_prob(self):
        item = self._analyze({'ts_code': '600567.SH', 'trade_date': '2026-11-18', 'close': 3.0,
                              'pb': 0.8, 'pe_ttm': -12.5, 'pb_status': 'verified',
                              'pe_status': 'not_applicable',
                              'details': {'period_end': '2026-06-30', 'pe_warning': 'negative_profit_not_scored'}})
        self.assertTrue(item['pe_is_loss'])
        self.assertAlmostEqual(item['pe'], -12.5)
        self.assertEqual(item['pe_score'], 0.0)
        self.assertEqual(item['win_prob_pe'], 0.50)

    def test_verified_positive_pe_computes_normally(self):
        item = self._analyze({'ts_code': '600567.SH', 'trade_date': '2026-11-18', 'close': 3.0,
                              'pb': None, 'pe_ttm': 8.0, 'pb_status': 'verified',
                              'pe_status': 'verified',
                              'details': {'period_end': '2026-06-30'}})
        self.assertFalse(item['pe_is_loss'])
        # API 契约：亏损时 pe=None；正值原样输出（loader 折算 8*3/3=8.0）
        self.assertIsNotNone(item['pe'])
        self.assertAlmostEqual(item['pe'], 8.0)
        anchor = item['anchor_pb']
        expected_pe_prob = round(build_portfolio._calc_metric_prob(item['pe'], anchor * 10.0, anchor * 25.0), 4)
        expected_pb_prob = round(build_portfolio._calc_metric_prob(item['pb'], anchor, anchor * 2.5), 4)
        self.assertEqual(item['win_prob_pe'], expected_pe_prob)
        self.assertAlmostEqual(item['win_prob'], (expected_pb_prob + expected_pe_prob) / 2.0)


if __name__ == '__main__':
    unittest.main()
