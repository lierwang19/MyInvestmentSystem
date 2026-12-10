import asyncio
from contextlib import contextmanager
from io import BytesIO
import sqlite3
import unittest
from unittest.mock import patch
from starlette.datastructures import UploadFile
from web.backend.api import watchlist
from web.backend.services.watchlist_import import parse_watchlist
_original_addition_quotes = watchlist._addition_quotes


class ParserTests(unittest.TestCase):
    def test_block_codes_preserve_leading_zeros_and_reject_market_mismatch(self):
        result=parse_watchlist(b'0000001\r\n1600000\r\n0000001\r\n0600000\r\n1000001\r\n2510300\r\n', '自选股.ebk')
        self.assertEqual([i['ts_code'] for i in result['items']], ['000001.SZ','600000.SH'])
        self.assertEqual(len(result['skipped']),4)
    def test_chinese_table_and_encoding(self):
        text='代码\t名称\t现价\n000001\t平安银行\t12.3\n600000\t浦发银行\t600123\n'
        for encoding in ('utf-8-sig','gb18030','utf-16'):
            result=parse_watchlist(text.encode(encoding),'自选股.txt')
            self.assertEqual(result['items'][0]['name'],'平安银行')
            self.assertEqual(len(result['items']),2)
    def test_actual_pingan_export_shape_and_beijing_stock(self):
        text='代码\t名称\t现价\n="300158"\t振东制药\t4.67\n="000833"\t粤桂股份\t16.78\n="920419"\t北交所股票\t12.3\n#数据来源:通达信\n'
        result=parse_watchlist(text.encode('gb18030'),'平安自选股.txt')
        self.assertEqual([row['ts_code'] for row in result['items']],['300158.SZ','000833.SZ'])
        self.assertEqual(len(result['skipped']),1)
        self.assertEqual(result['skipped'][0]['reason'],'北交所股票已自动剔除')
    def test_excel_workbook_numeric_codes_preserve_zeros(self):
        from openpyxl import Workbook
        workbook=Workbook();sheet=workbook.active
        sheet.append(['证券代码','名称'])
        sheet.append([1,'平安银行']);sheet.append(['600000','浦发银行'])
        sheet.append([920419,'北交所股票'])
        output=BytesIO();workbook.save(output);workbook.close()
        result=parse_watchlist(output.getvalue(),'自选.xlsx')
        self.assertEqual([row['ts_code'] for row in result['items']],['000001.SZ','600000.SH'])
        self.assertEqual(result['skipped'][0]['reason'],'北交所股票已自动剔除')
    def test_broker_text_with_xls_extension(self):
        text='代码\t名称\n="000833"\t粤桂股份\n#数据来源:通达信'
        self.assertEqual(parse_watchlist(text.encode('gb18030'),'自选.xls')['items'][0]['ts_code'],'000833.SZ')
    def test_corrupt_workbooks_are_rejected(self):
        for content in (b'PKgarbage',b'\xd0\xcf\x11\xe0garbage'):
            with self.subTest(content=content),self.assertRaises(ValueError):parse_watchlist(content,'bad.xls')
    def test_garbage_and_unsupported_files(self):
        for data,name in [(b'', 'empty.txt'),(b'abc','bad.txt'),(b'000001','file.exe'),(b'\x00\x01','bad.blk')]:
            with self.subTest(name=name),self.assertRaises(ValueError):parse_watchlist(data,name)
    def test_csv_code_column_is_explicit(self):
        result=parse_watchlist('名称,现价,证券代码\n平安银行,600123,000001\n'.encode(),'a.csv')
        self.assertEqual(result['items'][0]['ts_code'],'000001.SZ')


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:',check_same_thread=False);self.db.row_factory=sqlite3.Row
        self.db.execute("CREATE TABLE watchlist_stocks(id INTEGER PRIMARY KEY,ts_code TEXT UNIQUE,name TEXT CHECK(name!='bad'),added_price REAL,added_date TEXT,note TEXT,removed_at TEXT)")
        self.db.execute("INSERT INTO watchlist_stocks VALUES(1,'000001.SZ','原名',9,'2020-01-01','保留备注',NULL)")
        self.db.execute("INSERT INTO watchlist_stocks VALUES(2,'600000.SH','旧记录',8,'2020-01-01','旧备注','2020-02-01')")
        self.db.execute('ALTER TABLE watchlist_stocks ADD COLUMN sort_order INTEGER DEFAULT 0')
        for column in ('added_price_time','added_price_source','created_at','added_at'):
            self.db.execute(f'ALTER TABLE watchlist_stocks ADD COLUMN {column} TEXT')
        self.db.execute('CREATE TABLE stock_pool(ts_code TEXT,score REAL)')
        self.db.commit()
        @contextmanager
        def user():yield self.db
        @contextmanager
        def market():yield None
        self.patches=[patch.object(watchlist,'get_db',user),patch.object(watchlist,'_addition_quotes',return_value={}),patch('web.backend.database.get_market_db',market),patch('web.backend.services.production_market.enabled',return_value=False),patch('web.backend.api.analysis._get_industry_base_map',return_value={})]
        for p in self.patches:p.start()
    def tearDown(self):
        for p in reversed(self.patches):p.stop()
        self.db.close()
    def upload(self,text,preview=True):
        return asyncio.run(watchlist.import_watchlist(UploadFile(BytesIO(text.encode()),filename='自选.txt'),preview))
    def test_preview_then_merge_preserves_existing_and_is_repeatable(self):
        text='代码\t名称\n000001\t新名\n600000\t浦发银行\n000002\t万科Ａ\n000002\t重复\n'
        result=self.upload(text)
        self.assertEqual(result['counts'],dict(new=1,restore=1,existing=1))
        self.assertEqual(self.db.execute('select count(*) from watchlist_stocks').fetchone()[0],2)
        result=self.upload(text,False)
        self.assertEqual((result['added'],result['restored'],result['unchanged']),(1,1,1))
        row=self.db.execute("select * from watchlist_stocks where ts_code='000001.SZ'").fetchone()
        self.assertEqual((row['name'],row['added_price'],row['added_date'],row['note']),('原名',9,'2020-01-01','保留备注'))
        self.assertEqual(self.db.execute("select note from watchlist_stocks where ts_code='600000.SH'").fetchone()[0],'旧备注')
        self.assertEqual(self.upload(text,False)['unchanged'],3)
    def test_missing_history_stays_null_and_negative_low_is_preserved(self):
        import pandas as pd
        for low,errors,expected in [(0,{'low_all':'special_action'},None),(-1,{},-1)]:
            frame=pd.DataFrame([dict(ts_code='000001.SZ',latest=2,low_all=low,reference_errors=errors,reference_warning='adjusted_reference_unavailable' if errors else None)])
            with patch.object(watchlist,'_get_account_l1_weights',return_value=([],{})),patch('web.backend.api.analysis._load_market_data_from_db',return_value=frame):
                self.assertEqual(watchlist.get_watchlist()['data'][0]['low_all'],expected)
    def test_confirm_import_uses_live_quote_and_preserves_existing_baseline(self):
        quotes={'000001.SZ':dict(price=999),'000002.SZ':dict(price=12.34,quote_time='20261029150000',source='tencent_a')}
        with patch.object(watchlist,'_addition_quotes',return_value=quotes) as fetch:
            self.upload('代码\t名称\n000001\t平安银行\n000002\t万科\n',True)
            fetch.assert_not_called()
            self.upload('代码\t名称\n000001\t平安银行\n000002\t万科\n',False)
            fetch.assert_called_once_with(['000002.SZ'])
        row=self.db.execute("SELECT * FROM watchlist_stocks WHERE ts_code='000002.SZ'").fetchone()
        self.assertEqual((row['added_price'],row['added_price_time'],row['added_price_source']),(12.34,'20261029150000','realtime:tencent_a'))
        self.assertTrue(row['added_at'].startswith(row['added_date']))
        self.assertEqual(self.db.execute("SELECT added_price FROM watchlist_stocks WHERE ts_code='000001.SZ'").fetchone()[0],9)
    def test_new_live_fetch_updates_display_cache_without_using_previous_close(self):
        from web.backend.api.quotes import _quote_cache
        old=dict(_quote_cache)
        try:
            _quote_cache['000002.SZ']=dict(price=1)
            with patch('web.backend.services.quote_manager.quote_manager.fetch_a',return_value={'000002.SZ':dict(price=12.34,source='tencent_a'), '600000.SH':dict(price=0)}):
                # Bypass the per-test mock to exercise the real snapshot helper.
                quotes=_original_addition_quotes(['000002.SZ','600000.SH'])
                self.assertEqual(quotes['000002.SZ']['price'],12.34)
                self.assertNotIn('600000.SH',quotes)
                self.assertEqual(_quote_cache['000002.SZ']['price'],12.34)
        finally:
            _quote_cache.clear();_quote_cache.update(old)
    def test_snapshot_migration_preserves_old_prices_and_is_idempotent(self):
        from web.backend import migrate
        conn=sqlite3.connect(':memory:');conn.row_factory=sqlite3.Row
        conn.executescript("CREATE TABLE watchlist_stocks(id INTEGER PRIMARY KEY,ts_code TEXT,added_price REAL); INSERT INTO watchlist_stocks VALUES(1,'000001.SZ',9);")
        @contextmanager
        def old_db():yield conn
        try:
            with patch.object(migrate,'get_db',old_db):
                migrate.migrate_watchlist_table();migrate.migrate_watchlist_table()
            columns={row[1] for row in conn.execute('PRAGMA table_info(watchlist_stocks)')}
            self.assertTrue({'added_price_time','added_price_source','added_at'}<=columns)
            self.assertEqual(conn.execute('SELECT added_price FROM watchlist_stocks').fetchone()[0],9)
        finally:conn.close()
    def test_manual_add_and_restore_also_use_live_snapshot(self):
        for code in ('000002.SZ','600000.SH'):
            with patch.object(watchlist,'_addition_quotes',return_value={code:dict(price=12.34,quote_time='20261029150000',source='tencent_a')}):
                result=watchlist.add_watchlist_item(watchlist.AddWatchlistRequest(ts_code=code,name='实时样本'))
                self.assertEqual(result['data']['added_price'],12.34)
                row=self.db.execute('SELECT * FROM watchlist_stocks WHERE ts_code=?',(code,)).fetchone()
                self.assertEqual(row['added_price_source'],'realtime:tencent_a')
                self.assertTrue(row['added_at'].startswith(row['added_date']))
                self.assertIsNone(row['removed_at'])
    def test_scores_use_current_pb_even_when_stock_pool_is_empty(self):
        import pandas as pd
        # 得分=三好学生综合分（此处仅 PB 分项有效→按有效权重归一化），win_prob 用原著口径
        cfg={'positives':{'weights':{'pb':0.4,'pe_ttm':0.4,'distance_from_1y_low':0.2},'pb':{'anchor_default':1.0,'tiers_mode':'additive','anchors_by_industry':{'银行':2.5},'tiers':[{'delta':0,'score':100},{'else':25}]}}}
        for pb,industry,expected,expected_win in [(1,'银行',100.0,0.95),(1.5,'银行',100.0,0.95),(3,'银行',25.0,0.89),(-1,'银行',None,None),(0,'银行',None,None),(None,'银行',None,None),(1,'Unknown',None,None)]:
            frame=pd.DataFrame([dict(ts_code='000001.SZ',latest=10,pb=pb,anchor_industry=industry)])
            with patch.object(watchlist,'_get_account_l1_weights',return_value=([],{})),patch('web.backend.api.analysis._load_market_data_from_db',return_value=frame),patch('web.backend.api.analysis._get_scoring_config',return_value=cfg):
                row=watchlist.get_watchlist()['data'][0]
                self.assertEqual(row['score'],expected)
                if expected is None:
                    self.assertTrue(row['score_reason'])
                    self.assertIsNone(row['win_prob'])
                else:
                    self.assertEqual(row['score_source'],'current_pb_anchor')
                    self.assertAlmostEqual(row['win_prob'],expected_win)
    def test_batch_failure_rolls_back(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.upload('代码\t名称\n000002\t万科\n600001\tbad\n',False)
        self.assertEqual(self.db.execute('select count(*) from watchlist_stocks').fetchone()[0],2)
