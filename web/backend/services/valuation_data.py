"""Shared canonical valuation inputs. Never read legacy valuation or EPS tables."""
from datetime import date,datetime
from zoneinfo import ZoneInfo
import hashlib
import json
import math

MODEL_VERSION='tdx-current-v7'
SCHEMA='''
CREATE TABLE IF NOT EXISTS market_valuation_evidence(
 ts_code TEXT,kind TEXT,provider TEXT,observed_at TEXT,payload TEXT,sha256 TEXT,
 PRIMARY KEY(ts_code,kind,provider));
CREATE TABLE IF NOT EXISTS valuation_quote_reference(
 ts_code TEXT,trade_date TEXT,payload TEXT NOT NULL,sha256 TEXT NOT NULL,
 PRIMARY KEY(ts_code,trade_date));
CREATE TABLE IF NOT EXISTS market_capital_observation(
 ts_code TEXT,trade_date TEXT,total_shares TEXT,cache_updated TEXT,captured_at TEXT,
 source_sha256 TEXT,run_id TEXT,PRIMARY KEY(ts_code,trade_date));
CREATE TABLE IF NOT EXISTS market_valuation(
 ts_code TEXT,trade_date TEXT,close REAL,pb REAL,pe_ttm REAL,pb_candidate REAL,pe_candidate REAL,
 pb_status TEXT,pe_status TEXT,input_signature TEXT,details TEXT,calculated_at TEXT,
 PRIMARY KEY(ts_code,trade_date));
CREATE INDEX IF NOT EXISTS market_valuation_date ON market_valuation(trade_date);
'''


def finite(value):
    return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value)


def positive(value):return finite(value) and value>0


def digest(value):return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


def minimum_period(day):
    stamp=date.fromisoformat(day)
    return f'{stamp.year}-09-30' if stamp.month>=11 else f'{stamp.year}-06-30' if stamp.month>=9 else f'{stamp.year}-03-31' if stamp.month>=5 else f'{stamp.year-1}-09-30'


def financial_as_of(conn,price_day):
    # This is a current valuation, not a historical backtest. A previous close
    # remains the price basis until today's close; newly disclosed reports must
    # still be used once their independently validated receipt is published.
    latest=conn.execute('SELECT MAX(trade_date) FROM market_raw_daily').fetchone()[0]
    if latest!=price_day:return price_day
    row=conn.execute("SELECT value FROM market_metadata WHERE key='financial_receipt'").fetchone()
    if row is None:return price_day
    receipt=json.loads(row[0])
    cutoff=receipt.get('as_of',price_day);date.fromisoformat(cutoff)
    today=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    return max(price_day,today)


def snapshot(conn,codes,day,*,financial_cutoff=None):
    tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    basis_day=financial_cutoff or financial_as_of(conn,day)
    prices={};reports={};events={};quotes={};capital={};computed={}
    for offset in range(0,len(codes),400):
        batch=codes[offset:offset+400];marks=','.join('?' for _ in batch)
        for r in conn.execute(f'SELECT * FROM market_raw_daily WHERE ts_code IN ({marks}) AND trade_date=?',batch+[day]):prices[r['ts_code']]=dict(r)
        for r in conn.execute(f"SELECT payload FROM records WHERE source='financial' AND ts_code IN ({marks}) AND effective_date<=?",batch+[basis_day]):
            item=json.loads(r[0]);code=item['ts_code'];old=reports.get(code)
            if old is None or (item['period_end'],item['announce_date'])>(old['period_end'],old['announce_date']):reports[code]=item
        if 'tdx_financial_history' in tables:
            missing_fin=[c for c in batch if c not in reports]
            if missing_fin:
                hist_cols={r[1] for r in conn.execute("PRAGMA table_info(tdx_financial_history)")}
                if 'announce_date_verified' in hist_cols and 'raw_announce_date' in hist_cols:
                    m_marks=','.join('?' for _ in missing_fin)
                    latest_hist={}
                    for r in conn.execute(
                        f"SELECT ts_code,period_end,raw_announce_date,bvps,parent_equity,report_shares,source "
                        f"FROM tdx_financial_history WHERE ts_code IN ({m_marks}) "
                        f"AND announce_date_verified=1 AND COALESCE(raw_announce_date,'')!='' "
                        f"AND raw_announce_date<=?",
                        missing_fin+[basis_day],
                    ):
                        code=r[0];item=dict(
                            ts_code=code,
                            period_end=r[1],
                            announce_date=r[2],
                            bvps=r[3],
                            parent_equity=r[4],
                            report_shares=r[5] if positive(r[5]) else None,
                            source=r[6] or 'tdx_financial_history',
                            fallback='tdx_financial_history',
                        )
                        old=latest_hist.get(code)
                        if old is None or (item['period_end'],item['announce_date'])>(old['period_end'],old['announce_date']):
                            latest_hist[code]=item
                    for code,item in latest_hist.items():
                        # 先锁定截至基准日最新已核实披露报告，再校验关键字段；绝不跳过缺失净资产的新报告而沿用旧报告
                        if finite(item.get('parent_equity')):
                            reports[code]=item
        for r in conn.execute(f"SELECT payload FROM records WHERE source='gbbq' AND ts_code IN ({marks}) AND effective_date<=? ORDER BY effective_date",batch+[basis_day]):
            item=json.loads(r[0]);events.setdefault(item['ts_code'],[]).append(item)
        for table,output in [('valuation_quote_reference',quotes),('market_capital_observation',capital),('market_valuation',computed)]:
            if table in tables:
                for r in conn.execute(f'SELECT * FROM {table} WHERE ts_code IN ({marks}) AND trade_date=?',batch+[day]):output[r['ts_code']]=dict(r)
    packages={(r['source'],r['source_key']):dict(r) for r in conn.execute("SELECT * FROM imports WHERE source IN ('financial','gbbq')")}
    meta={r[0]:json.loads(r[1]) if r[0] in ('financial_receipt','capital_receipt','corporate_actions_receipt') else r[1] for r in conn.execute('SELECT key,value FROM market_metadata')}
    known={r[0] for r in conn.execute("SELECT ts_code FROM records WHERE source='daily' AND source_key=?",(day.replace('-',''),))}
    no_trade={r[0] for r in conn.execute("SELECT ts_code FROM records WHERE source='daily' AND source_key=? AND json_extract(payload,'$.status')='no_trade'",(day.replace('-',''),))}
    from web.backend.services.valuation_verification import load
    evidence=load(conn,codes)
    return dict(evidence=evidence,financial_as_of=basis_day,prices=prices,reports=reports,events=events,quotes=quotes,capital=capital,computed=computed,packages=packages,meta=meta,known=known,no_trade=no_trade)


def signature(data,code,day):
    report=data['reports'].get(code);package=data['packages'].get(('financial',report['period_end'].replace('-',''))) if report else None
    return digest([MODEL_VERSION,day,data.get('financial_as_of',day),data['prices'].get(code),report,
        package,data['packages'].get(('gbbq','current')),data['meta'].get('financial_receipt'),
        data['capital'].get(code),data['meta'].get('capital_receipt'),data['meta'].get('corporate_actions_receipt')])


def input_state(data,code,day):
    report=data['reports'].get(code);price=data['prices'].get(code)
    if data['known'] and code not in data['known'] and not price:return 'unmatched'
    if code in data['no_trade']:return 'no_trade'
    if not price or not positive(price.get('close')):return 'missing_price'
    if not report:return 'missing_financial'
    if report['period_end']<minimum_period(data.get('financial_as_of',day)):return 'stale_financial'
    if not finite(report.get('bvps')) or not finite(report.get('parent_profit_ttm')):return 'missing_financial_fields'
    return 'ready'


def results(conn,codes,day):
    """Exact-date formal outputs; missing or stale outputs never fall back to old tables."""
    data=snapshot(conn,codes,day);output={}
    for code in codes:
        row=data['computed'].get(code)
        if row and row['input_signature']==signature(data,code,day):output[code]=dict(row,details=json.loads(row['details']))
    return output
