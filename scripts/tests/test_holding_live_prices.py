import sqlite3
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from fastapi import HTTPException
from web.backend.services.holding_prices import display_prices
from web.backend.services.quote_fetchers.tencent_fetcher import TencentFetcher
from web.backend.api import analysis


class LiveHoldingTests(unittest.TestCase):
    def setUp(self):
        self.pb_policy=patch('web.backend.services.current_pb.policy',return_value=dict(enabled=False))
        self.pb_policy.start()
    def test_unusable_lows_do_not_become_zero_returns(self):
        for low in (None, 0, float('nan'), float('inf')):
            self.assertIsNone(analysis._rise_from_low(9.87, low))
        self.assertEqual(analysis._rise_from_low(10, 10), 0)
        self.assertEqual(analysis._rise_from_low(12, 10), 20)
        self.assertEqual(analysis._rise_from_low(6.94, -1.14), 708.77)
        self.assertEqual(analysis._rise_from_low(12, -4.71), 354.78)

    def test_loaded_returns_use_live_price_and_preserve_invalid_history(self):
        @contextmanager
        def no_market():yield None
        reference={'600000.SH': dict(latest=10,low_252d=8,low_756d=5,low_all=-4.71)}
        with patch('web.backend.database.get_market_db',no_market), \
             patch.object(analysis,'_get_industry_base_map',return_value={}), \
             patch('web.backend.services.production_market.enabled',return_value=True), \
             patch('web.backend.services.production_market.reference_prices',return_value=reference), \
             patch('web.backend.services.holding_prices.live_prices',return_value={'600000.SH':{'price':12}}):
            row=analysis._load_market_data_from_db(['600000.SH']).iloc[0]
            self.assertEqual(row['rise_from_1y_low_pct'],50)
            self.assertEqual(row['rise_from_3y_low_pct'],140)
            self.assertEqual(row['rise_from_all_low_pct'],354.78)

    def tearDown(self):
        self.pb_policy.stop()
        analysis._HOLDINGS_RESPONSE_CACHE.clear()

    def test_analysis_response_uses_live_value_and_profit_during_daily_outage(self):
        from scripts.tests.test_accounts_db_performance import _init_user_db
        conn=sqlite3.connect(':memory:');conn.row_factory=sqlite3.Row;_init_user_db(conn)
        conn.execute("INSERT INTO accounts(id,name,cash_balance) VALUES('live','live',1000)")
        conn.execute("INSERT INTO holdings(account_id,ts_code,name,quantity,cost_price,total_cost) VALUES('live','600000.SH','fixture',100,10,1000)")
        conn.commit()
        @contextmanager
        def user_db():yield conn
        @contextmanager
        def no_market():yield None
        try:
            with patch('web.backend.database.get_db',user_db), \
                 patch('web.backend.database.get_market_db',no_market), \
                 patch.object(analysis,'_get_industry_base_map',return_value={}), \
                 patch('web.backend.services.production_market.cache_token',side_effect=HTTPException(503)), \
                 patch('web.backend.services.production_market.enabled',return_value=True), \
                 patch('web.backend.services.production_market.reference_prices',side_effect=HTTPException(503)), \
                 patch('web.backend.services.holding_prices.live_prices',return_value={'600000.SH':{'price':12,'quote_time':'20261028103105','change_pct':-2.5,'change_amt':-.31,'prev_close':12.31}}):
                result=analysis.analyze_holdings('live')
                self.assertEqual(result['total_assets'],2200)
                self.assertEqual(result['holdings'][0]['price'],12)
                self.assertEqual(result['holdings'][0]['market_value'],1200)
                self.assertEqual(result['holdings'][0]['profit'],200)
                self.assertEqual(result['holdings'][0]['price_source'],'realtime')
                self.assertEqual(result['holdings'][0]['price_time'],'20261028103105')
                self.assertEqual(result['holdings'][0]['_rt_change_pct'],-2.5)
                self.assertEqual(result['holdings'][0]['change_amt'],-.31)
                self.assertEqual(result['holdings'][0]['prev_close'],12.31)
                self.assertIsNone(result['holdings'][0]['low_252d'])
                for low,expected in [(-4.71,354.78),(0,None),(12,0),(10,20)]:
                    analysis._HOLDINGS_RESPONSE_CACHE.clear()
                    reference={'600000.SH':dict(latest=10,low_252d=8,low_756d=5,low_all=low,source_warning='adjusted_reference_unavailable',reference_errors={'low_all':'Category 12 on 20060417 requires separate validation'})} if low == 0 else {'600000.SH':dict(latest=10,low_252d=8,low_756d=5,low_all=low)}
                    with patch('web.backend.services.production_market.reference_prices',return_value=reference):
                        item=analysis.analyze_holdings('live')['holdings'][0]
                        self.assertEqual(item['rise_from_all_low_pct'],expected)
                        self.assertEqual(item['yearly_growth'],50)
                        self.assertEqual(item['rise_from_3y_low_pct'],140)
                from web.backend.services.production_market import sh_now
                stamp=sh_now().strftime('%Y%m%d%H%M%S')
                # score=三好学生综合分：本场景日参考缺失（低点/PE 分项不可用），
                # 仅 PB 分项有效 → 归一化后=100.0；胜算按原著口径 PB<=锚点(公路铁路0.5)
                # 一律0.95 → X=2P-1=0.9 → 目标仓位0.03*0.9=0.027
                for price,reference,expected_pb,score,target in [(12,.2,.2,100.0,.027),(18,.3,.3,100.0,.027),(12,1,None,None,0)]:
                    analysis._HOLDINGS_RESPONSE_CACHE.clear()
                    finance={'600000.SH':dict(pb_source='tdx_financial_current',pb_bvps=60,pb_period_end='2026-06-30',pb_announce_date='2026-08-20')}
                    quote={'600000.SH':dict(price=price,pb_reference=reference,source='tencent_a',quote_time=stamp)}
                    with patch('web.backend.services.current_pb.financials',return_value=finance), \
                         patch('web.backend.services.holding_prices.live_prices',return_value=quote), \
                         patch.object(analysis,'_get_industry_base_map',return_value={'600000.SH':dict(tdx_l1='金融',tdx_l2='公路铁路',anchor_industry='公路铁路')}):
                        item=analysis.analyze_holdings('live')['holdings'][0]
                        self.assertEqual(item['pb'],expected_pb)
                        self.assertEqual(item['score'],score)
                        self.assertAlmostEqual(item['target_weight'],target)
                        if expected_pb is None:self.assertIsNone(item['suggestion'])
        finally:conn.close()

    def test_live_wins_over_downloaded_close(self):
        with patch('web.backend.services.production_market.enabled', return_value=True), \
             patch('web.backend.services.production_market.raw_prices', return_value={'600000.SH': {'price': 9}}), \
             patch('web.backend.services.holding_prices.live_prices', return_value={'600000.SH': {'price': 12}}):
            self.assertEqual(display_prices(['600000.SH'], {'600000.SH': 8}), {'600000.SH': 12})

    def test_daily_outage_does_not_block_live_or_legacy_fallback(self):
        with patch('web.backend.services.production_market.enabled', return_value=True), \
             patch('web.backend.services.production_market.raw_prices', side_effect=HTTPException(503)), \
             patch('web.backend.services.holding_prices.live_prices', return_value={'600000.SH': {'price': 12}}):
            self.assertEqual(display_prices(['600000.SH','000001.SZ'], {'000001.SZ': 7}),
                             {'600000.SH': 12, '000001.SZ': 7})

    def test_analysis_loads_live_price_with_daily_outage(self):
        @contextmanager
        def no_market():
            yield None
        with patch('web.backend.database.get_market_db', no_market), \
             patch.object(analysis, '_get_industry_base_map', return_value={}), \
             patch('web.backend.services.production_market.enabled', return_value=True), \
             patch('web.backend.services.production_market.reference_prices', side_effect=HTTPException(503)), \
             patch('web.backend.services.holding_prices.live_prices', return_value={'600000.SH': {'price': 12}}):
            row = analysis._load_market_data_from_db(['600000.SH']).iloc[0]
            self.assertEqual(row['latest'], 12)
            self.assertEqual(row['price_source'], 'realtime')
            self.assertEqual(row['reference_warning'], 'adjusted_reference_unavailable')
            self.assertEqual(row['low_252d'], 0)

    def test_hk_rmb_counter_prefers_direct_cny_quote(self):
        """8xxxx.HK 直查报价本身就是 CNY：直接用不乘汇率；借用港币柜台价才乘 fx。"""
        conn = sqlite3.connect(':memory:')
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE daily_price (ts_code TEXT, trade_date TEXT, open REAL,"
                     " high REAL, low REAL, close REAL, vol REAL, amount REAL)")
        conn.execute("INSERT INTO daily_price VALUES('01810.HK','2026-01-05',9,9.2,8.0,9.0,100,100)")
        conn.execute("INSERT INTO daily_price VALUES('01810.HK','2026-10-27',10,10.4,9.5,10.0,100,100)")
        conn.commit()

        @contextmanager
        def market_db():
            yield conn

        try:
            base = [patch('web.backend.database.get_market_db', market_db),
                    patch.object(analysis, '_get_industry_base_map', return_value={}),
                    patch('web.backend.services.production_market.enabled', return_value=False),
                    patch('web.backend.services.production_market.policy', return_value={}),
                    patch('web.backend.services.current_pb.financials', return_value={}),
                    patch.object(analysis, 'get_hkd_cny_rate', return_value=0.9)]
            with base[0], base[1], base[2], base[3], base[4], base[5], \
                 patch('web.backend.services.holding_prices.live_prices',
                       return_value={'01810.HK': {'price': 10.0, 'change_pct': 1.0},
                                     '81810.HK': {'price': 9.5, 'change_pct': 1.2}}):
                row = analysis._load_market_data_from_db(['81810.HK']).iloc[0]
                self.assertEqual(row['latest'], 9.5)  # 直查 CNY 价，不乘 0.9
                self.assertEqual(row['_rt_change_pct'], 1.2)
                self.assertAlmostEqual(row['low_252d'], 8.0 * 0.9)  # 借用历史低点仍折算
            with base[0], base[1], base[2], base[3], base[4], base[5], \
                 patch('web.backend.services.holding_prices.live_prices',
                       return_value={'01810.HK': {'price': 10.0}}):
                row = analysis._load_market_data_from_db(['81810.HK']).iloc[0]
                self.assertAlmostEqual(row['latest'], 10.0 * 0.9)  # 无直查价时回退借用柜台乘 fx
        finally:
            conn.close()

    def test_beijing_live_route_preserves_exchange(self):
        self.assertEqual(TencentFetcher._to_sina('920002.BJ'), 'bj920002')
        parts = [''] * 38
        parts[0] = 'v_bj920002="51'
        parts[1:4] = ['fixture', '920002', '12']
        parts[30] = '20261028150000'
        row = TencentFetcher._parse('~'.join(parts))['920002.BJ']
        self.assertEqual(row['price'], 12)
        self.assertEqual(row['quote_time'], '20261028150000')
        parts.extend(['']*(47-len(parts)));parts[46]='--'
        self.assertEqual(TencentFetcher._parse('~'.join(parts))['920002.BJ']['price'],12)
        parts[46]='1.25'
        self.assertEqual(TencentFetcher._parse('~'.join(parts))['920002.BJ']['pb_reference'],1.25)


if __name__ == '__main__':
    unittest.main()
