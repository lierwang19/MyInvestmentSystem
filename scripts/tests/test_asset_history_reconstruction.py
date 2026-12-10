import sqlite3
from web.backend.services.asset_history import reconstruct


def fixture():
    u=sqlite3.connect(':memory:'); u.row_factory=sqlite3.Row
    u.executescript('''
      CREATE TABLE accounts(id TEXT,cash_balance REAL);
      CREATE TABLE holdings(account_id TEXT,ts_code TEXT,quantity INTEGER);
      CREATE TABLE transactions(account_id TEXT,ts_code TEXT,trans_type TEXT,amount INTEGER,total_amt REAL,fee REAL,stamp_tax REAL,date TEXT,id INTEGER);
      CREATE TABLE capital_flows(account_id TEXT,flow_type TEXT,amount REAL,date TEXT,id INTEGER);
      INSERT INTO accounts VALUES ('a',120);
      INSERT INTO holdings VALUES ('a','600001.SH',5);
      INSERT INTO transactions VALUES ('a','600001.SH','BUY',10,100,0,0,'2026-01-01',1);
      INSERT INTO transactions VALUES ('a','600001.SH','SELL',-5,70,0,0,'2026-01-03',2);
      INSERT INTO capital_flows VALUES ('a','DEPOSIT',150,'2026-01-01',1);
    ''')
    m=sqlite3.connect(':memory:');m.row_factory=sqlite3.Row
    m.executescript('''CREATE TABLE market_raw_daily(ts_code TEXT,trade_date TEXT,close REAL,PRIMARY KEY(ts_code,trade_date));
      INSERT INTO market_raw_daily VALUES ('000001.SZ','2026-01-02',10),('000001.SZ','2026-01-03',10),
      ('600001.SH','2026-01-02',12),('600001.SH','2026-01-03',14);''')
    return u,m


def test_reverse_sell_and_cash_on_trade_date():
    u,m=fixture(); r=reconstruct(u,m,'a',30)
    assert r['quantity_differences'] == []
    assert r['cash_difference'] == 0
    assert [(x['date'],x['cash_balance'],x['total_assets']) for x in r['data']] == [
        ('2026-01-02',50,170),('2026-01-03',120,190)]


def test_missing_or_stale_price_is_gap_and_reconciliation_is_exposed():
    u,m=fixture();u.execute("UPDATE holdings SET quantity=7")
    m.execute("DELETE FROM market_raw_daily WHERE ts_code='600001.SH'")
    r=reconstruct(u,m,'a',30)
    assert r['quantity_differences'] == [{'ts_code':'600001.SH','current':7,'replayed':5}]
    assert all(x['total_assets'] is None and x['missing_codes']==['600001.SH'] for x in r['data'])


def test_carried_close_is_marked_and_not_carried_indefinitely():
    u,m=fixture();m.execute("DELETE FROM market_raw_daily WHERE ts_code='600001.SH' AND trade_date='2026-01-03'")
    r=reconstruct(u,m,'a',30)
    assert r['data'][-1]['total_assets']==180
    assert r['data'][-1]['carried_codes']==['600001.SH']


def test_fund_sale_removes_fund_and_adds_net_proceeds_to_cash(monkeypatch):
    u,m=fixture()
    u.execute("UPDATE holdings SET quantity=0")
    u.execute("UPDATE accounts SET cash_balance=120")
    u.execute("UPDATE transactions SET ts_code='162719.SH'")
    from web.backend.services import asset_history
    monkeypatch.setattr(asset_history, '_fund_prices', lambda *args: (
        ('2026-01-02',12),('2026-01-03',14)))
    # The sale closes the position, so it cannot be valued again after the proceeds arrive.
    u.execute("UPDATE transactions SET amount=-10,total_amt=70 WHERE trans_type='SELL'")
    r=reconstruct(u,m,'a',30)
    assert r['data'][0]['total_assets'] == 170
    assert r['data'][1]['total_assets'] == 120
    assert r['fund_exchange_aliases'] == ['162719.SH']


def test_price_source_retries_without_proxy_and_checks_exact_code(monkeypatch):
    from web.backend.services import asset_history
    import requests
    calls=[]
    class Response:
        def raise_for_status(self): pass
        def json(self): return {'data': {'code': '83690', 'klines': ['2026-01-02,10,11,12,9,100,1000']}}
    def get(url, **kwargs):
        calls.append(kwargs)
        if kwargs['proxies'] is not None: raise requests.ConnectionError('unavailable')
        return Response()
    monkeypatch.setenv('ASSET_HISTORY_PROXY', 'http://127.0.0.1:7890')
    monkeypatch.setattr(requests, 'get', get)
    assert asset_history._eastmoney_prices('116','83690','2026-01-01','2026-01-03') == (('2026-01-02',11.0),)
    assert len(calls)==2 and calls[0]['params']['secid']=='116.83690'
