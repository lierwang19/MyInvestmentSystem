"""Daily parent-equity PB. ETL owns all writes; API reads saved results only.

No historical reconstruction from current financial packages. A revision is a
new, timestamped observation of the same close, never an overwritten audit row.
"""
from contextlib import closing
import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
import re
import sqlite3

from web.backend.services import valuation_data

VERSION = 'a-share-common-equity-pb-v3-with-csindex'


def _capital(*args):
    # The publisher/worker runs on the host without FastAPI dependencies.
    from web.backend.services.canonical_valuation import _capital as implementation
    return implementation(*args)


SCHEMA = '''
CREATE TABLE IF NOT EXISTS market_aggregate_stock(
 ts_code TEXT PRIMARY KEY,name TEXT,industry TEXT,classification_source TEXT,
 first_seen TEXT NOT NULL,last_seen TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS market_aggregate_suspension(
 ts_code TEXT PRIMARY KEY,since TEXT NOT NULL,name TEXT,source TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS market_aggregate_delisting(
 ts_code TEXT PRIMARY KEY,effective_date TEXT NOT NULL,name TEXT,source TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS market_aggregate_run(
 id INTEGER PRIMARY KEY,trade_date TEXT NOT NULL,input_signature TEXT NOT NULL,
 calculated_at TEXT NOT NULL,status TEXT NOT NULL,payload TEXT NOT NULL,
 UNIQUE(trade_date,input_signature));
CREATE INDEX IF NOT EXISTS market_aggregate_day ON market_aggregate_run(trade_date,id);
CREATE TABLE IF NOT EXISTS market_aggregate_current(trade_date TEXT PRIMARY KEY,run_id INTEGER NOT NULL);
INSERT OR IGNORE INTO market_aggregate_current SELECT trade_date,MAX(id) FROM market_aggregate_run GROUP BY trade_date;
CREATE TABLE IF NOT EXISTS market_aggregate_member(
 run_id INTEGER NOT NULL,ts_code TEXT NOT NULL,payload TEXT NOT NULL,
 PRIMARY KEY(run_id,ts_code));
'''


def receipt_fingerprint(meta):
    """Manifest checks alone are not data revisions (timestamps/transfer vary)."""
    output={}
    for key,fields in [('financial_receipt',('as_of','index_sha256','gbbq_sha256')),
                       ('corporate_actions_receipt',('as_of','sha256')),
                       ('capital_receipt',('trade_date','source_sha256','run_id'))]:
        receipt=meta.get(key,{})
        output[key]={f:receipt.get(f) for f in fields}
        if key=='financial_receipt':
            output[key]['packages']=sorted((p.get('source'),p.get('key'),p.get('sha256')) for p in receipt.get('packages',[]))
    return valuation_data.digest(output)


def publication_fingerprint(conn,day):
    return valuation_data.digest([(r[0],json.loads(r[1]).get('signature')) for r in conn.execute(
        "SELECT source,receipt FROM market_publications WHERE as_of=? AND source IN ('official','desktop') ORDER BY source",(day,))])


def hs_a(code):
    return ((code.endswith('.SZ') and code.startswith(('00','30')))
            or (code.endswith('.SH') and code.startswith(('60','68'))))


def in_delisting_period(name):
    """Exchange short names identify securities in delisting consolidation."""
    name = (name or '').strip()
    return name.startswith('退市') or name.endswith('退')


def decimal(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def aggregate(rows):
    valid = [r for r in rows if r['eligible']]
    mv = sum((Decimal(r['market_value']) for r in valid), Decimal(0))
    equity = sum((Decimal(r['parent_equity']) for r in valid), Decimal(0))
    complete = len(valid) == len(rows) and bool(rows) and equity > 0
    return dict(target_count=len(rows),calculated_count=len(valid),missing_count=len(rows)-len(valid),
                market_value=str(mv),parent_equity=str(equity),
                pb=float(mv/equity) if complete else None,
                negative_equity_count=sum(Decimal(r['parent_equity'])<0 for r in valid))


def aggregate_csindex(rows):
    """CSI Index official V1.1 comparison: FN271×A-share ratio, negatives excluded.

    PDF rule 4 drops negative-equity members from the population before any
    completeness gate; the remaining sample must still be fully calculable.
    """
    included, excluded_negative = [], 0
    for r in rows:
        raw = decimal(r.get('raw_parent_equity'))
        if raw is not None and raw <= 0:
            excluded_negative += 1
            continue
        included.append(r)
    valid = [r for r in included if r['eligible']]
    mv = sum((Decimal(r['market_value']) for r in valid), Decimal(0))
    equity = sum((Decimal(r['csindex_equity']) for r in valid), Decimal(0))
    complete = bool(included) and len(valid) == len(included) and equity > 0
    return dict(target_count=len(rows),calculated_count=len(valid),missing_count=len(included)-len(valid),
                market_value=str(mv),parent_equity=str(equity),
                pb=float(mv/equity) if complete else None,
                excluded_negative_equity_count=excluded_negative)


def _load_bh_shares(root, codes):
    """Read-only local fallback for reports ingested before FN240/241 were mapped.

    Scans the most recent downloaded official financial packages inside the
    isolated TDX archive and returns (report_shares, b_shares, h_shares) per
    code, newest period first. A missing archive (offline tests, fresh machine)
    yields {}.
    """
    root = Path(root)
    wanted = {code for code in codes if code}
    output = {}
    catalog = root / 'data/tdx_local/catalog.sqlite'
    if not wanted or not catalog.is_file():
        return output
    from scripts.etl.tdx_sync.formats import parse_financial
    archive_root = catalog.parent
    try:
        with closing(sqlite3.connect(catalog.resolve().as_uri() + '?mode=ro', uri=True, timeout=30)) as conn:
            packages = conn.execute('''SELECT d.source_key,d.local_path FROM current_downloads c
                JOIN downloads d ON d.source=c.source AND d.source_key=c.source_key AND d.sha256=c.sha256
                WHERE c.source='financial' ORDER BY c.source_key DESC LIMIT 4''').fetchall()
    except sqlite3.Error:
        return {}
    for period,relative in packages:
        if len(output) == len(wanted):break
        path = archive_root / Path(relative)
        if not path.is_file():continue
        try:
            rows,_ = parse_financial(path,period)
        except Exception:
            continue  # a damaged or partial package must never block publication
        for row in rows:
            code = row.get('ts_code')
            if code not in wanted or code in output:continue
            total,b_shares,h_shares = decimal(row.get('report_shares')),decimal(row.get('b_shares')),decimal(row.get('h_shares'))
            if total is None or total<=0:continue  # FN238 anchors the B/H split
            output[code] = (total,b_shares or Decimal(0),h_shares or Decimal(0))
    return output


def collect(conn, root, day):
    """Bounded exact-day universe plus tracked prior members: missing != delisted.

    A vanished member blocks publication until suspension/delisting is verified.
    Initial universe is the accepted official daily roster, not an old CSV list.
    """
    seed=root/'config/market_aggregate_metadata.json'
    meta = json.loads(seed.read_text(encoding='utf-8')) if seed.exists() else {}
    for code,item in meta.get('suspensions',{}).items():
        conn.execute('''INSERT INTO market_aggregate_suspension(ts_code,since,name,source,valid_through) VALUES(?,?,?,?,?)
            ON CONFLICT(ts_code) DO UPDATE SET since=excluded.since,name=excluded.name,source=excluded.source,valid_through=excluded.valid_through''',
            (code,item['since'],item.get('name'),item['source'],item.get('valid_through')))
    # Durable metadata, including verified suspension & delisting evidence, lives in market.db.
    meta['suspensions']={r['ts_code']:dict(since=r['since'],name=r['name'],source=r['source'],valid_through=r['valid_through'])
                         for r in conn.execute('SELECT * FROM market_aggregate_suspension')}
    for code,item in meta.get('delistings',{}).items():
        if isinstance(item, dict) and item.get('effective_date') and item.get('source'):
            conn.execute('''INSERT INTO market_aggregate_delisting(ts_code,effective_date,name,source) VALUES(?,?,?,?)
                ON CONFLICT(ts_code) DO UPDATE SET effective_date=excluded.effective_date,name=excluded.name,source=excluded.source''',
                (code,str(item['effective_date'])[:10],item.get('name'),str(item['source'])))
    meta['delistings']={r['ts_code']:dict(effective_date=r['effective_date'],name=r['name'],source=r['source'])
                        for r in conn.execute('SELECT * FROM market_aggregate_delisting')}
    daily = {}
    for row in conn.execute("SELECT payload FROM records WHERE source='daily' AND source_key=?",(day.replace('-',''),)):
        item = json.loads(row[0])
        if hs_a(item['ts_code']):daily[item['ts_code']] = item
    if not daily:raise ValueError('目标日没有已发布的沪深A股清单')
    latest = conn.execute('SELECT MAX(trade_date) FROM market_raw_daily').fetchone()[0]
    if day != latest:raise ValueError('不使用当前财务包回填历史整体PB')
    classification={}
    ind_csv_path = root / 'stock_industry_base.csv'
    try:
        user_db = root / 'data/user_data.db'
        if user_db.is_file():
            with closing(sqlite3.connect(user_db.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as ucon:
                ptr_row = ucon.execute("SELECT value FROM system_settings WHERE key='industry_sync_version'").fetchone()
                if ptr_row and ptr_row[0]:
                    ptr = json.loads(str(ptr_row[0]))
                    if isinstance(ptr, dict):
                        data_root = (root / 'data').resolve()
                        releases_root = (data_root / 'industry_releases').resolve()
                        csv_rel = ptr.get('csv_rel')
                        resolved_csv = None
                        if isinstance(csv_rel, str) and csv_rel and '..' not in Path(csv_rel).parts:
                            rel_p = (data_root / csv_rel).resolve()
                            if rel_p.is_relative_to(data_root) and rel_p.is_file():
                                resolved_csv = rel_p
                        if resolved_csv is None and isinstance(ptr.get('csv_path'), str) and ptr['csv_path']:
                            raw_p = ptr['csv_path']
                            if Path(raw_p).is_file():
                                resolved_csv = Path(raw_p)
                            else:
                                norm = raw_p.replace('\\', '/')
                                marker = '/data/industry_releases/'
                                idx = norm.find(marker)
                                tail = norm[idx + len(marker):] if idx >= 0 else (
                                    norm[len('data/industry_releases/'):] if norm.startswith('data/industry_releases/') else ''
                                )
                                if tail and '..' not in Path(tail).parts:
                                    remapped = (releases_root / tail).resolve()
                                    if remapped.is_relative_to(releases_root) and remapped.is_file():
                                        resolved_csv = remapped
                        if resolved_csv is not None:
                            ind_csv_path = resolved_csv
    except Exception:
        pass
    if ind_csv_path.exists():
        with ind_csv_path.open(encoding='utf-8-sig', newline='') as stream:
            classification = {r['ts_code']:dict(name=r['name'],industry=r['tdx_l1'],source='通达信行业映射') for r in csv.DictReader(stream)}
    classification.update(meta.get('classification',{}))
    stocks = {r['ts_code']:dict(r) for r in conn.execute('SELECT * FROM market_aggregate_stock WHERE first_seen<=?',(day,))}
    codes = sorted(
        set(stocks)
        | set(daily)
        | {c for c,s in meta.get('suspensions',{}).items() if s['since']<=day and hs_a(c)}
        | {c for c,d in meta.get('delistings',{}).items() if d['effective_date']<=day and hs_a(c)}
    )
    inputs = valuation_data.snapshot(conn,codes,day,financial_cutoff=day)
    rows = []
    excluded = []
    # Stored reports predate FN240/241; the local archive backfills B/H share counts.
    pending_bh = [c for c in codes if (inputs['reports'].get(c) or {}).get('b_shares') is None
                  and (inputs['reports'].get(c) or {}).get('h_shares') is None]
    bh_fallback = _load_bh_shares(root,pending_bh)
    for code in codes:
        current = daily.get(code,{})
        prior = stocks.get(code,{})
        info = classification.get(code,{})
        name = current.get('name') or prior.get('name') or meta.get('suspensions',{}).get(code,{}).get('name')
        quote = inputs['prices'].get(code)
        suspension = meta.get('suspensions',{}).get(code)
        if quote is None and current.get('status') == 'no_trade' and not suspension and not prior:
            has_trade_history = conn.execute(
                'SELECT 1 FROM market_raw_daily WHERE ts_code=? AND trade_date<=? LIMIT 1',
                (code, day),
            ).fetchone() is not None
            has_report = bool((inputs['reports'].get(code) or {}).get('parent_equity') is not None)
            has_capital = _capital(inputs, code, day, {})[0] is not None
            if not has_trade_history and not has_report and not has_capital:
                excluded.append(dict(ts_code=code, name=name, reason='未上市新股（无历史成交、无股本与财报）'))
                continue
        # Existing database classification remains available if a CSV row vanishes.
        industry = info.get('industry') or prior.get('industry')
        source = info.get('source') or prior.get('classification_source')
        conn.execute('''INSERT INTO market_aggregate_stock VALUES(?,?,?,?,?,?)
          ON CONFLICT(ts_code) DO UPDATE SET name=excluded.name,industry=excluded.industry,
          classification_source=excluded.classification_source,last_seen=excluded.last_seen''',
          (code,name,industry,source,prior.get('first_seen',day),day if current else prior.get('last_seen','')))
        delisting = meta.get('delistings',{}).get(code)
        if delisting and delisting.get('effective_date') and str(delisting['effective_date'])[:10] <= day:
            excluded.append(dict(
                ts_code=code,
                name=name or delisting.get('name'),
                reason='已确认摘牌',
                status='delisted',
                delisting_confirmed=True,
                effective_date=str(delisting['effective_date'])[:10],
                source=delisting.get('source'),
            ))
            continue
        if in_delisting_period(name):
            excluded.append(dict(
                ts_code=code,
                name=name,
                reason='退市整理期',
                status='delisting_period',
                delisting_confirmed=False,
                effective_date=str(delisting['effective_date'])[:10] if (delisting and delisting.get('effective_date')) else None,
            ))
            continue
        price = decimal(quote['close']) if quote else None
        price_date = day if quote else None
        price_source = 'market_raw_daily' if quote else None
        if price is None and current.get('status') == 'no_trade':
            price = decimal(current.get('previous'));price_date = day;price_source = 'tdx_no_trade_previous'
        if (price is None and not current and suspension and suspension['since']<=day
                and (not suspension['valid_through'] or day<=suspension['valid_through'])
                and prior.get('last_seen','')<suspension['since']):
            old = conn.execute('SELECT trade_date,close FROM market_raw_daily WHERE ts_code=? AND trade_date<? ORDER BY trade_date DESC LIMIT 1',(code,day)).fetchone()
            if old:
                price = decimal(old['close']);price_date = old['trade_date'];price_source = 'verified_suspension_last_close'
        shares, capital = _capital(inputs,code,day,{})
        shares = decimal(shares)
        report = inputs['reports'].get(code,{})
        equity = decimal(report.get('parent_equity'))
        b_shares,h_shares = decimal(report.get('b_shares')),decimal(report.get('h_shares'))
        report_shares = decimal(report.get('report_shares'))
        if (b_shares is None and h_shares is None) or report_shares is None:
            total,b_fallback,h_fallback = bh_fallback.get(code,(None,None,None))
            if b_shares is None and h_shares is None:
                b_shares,h_shares = b_fallback,h_fallback
            report_shares = report_shares or total
        non_a = max(Decimal(0),(b_shares or Decimal(0))+(h_shares or Decimal(0)))
        a_share_ratio = (max(Decimal(0),(report_shares-non_a)/report_shares)
                         if (report_shares and report_shares>0 and non_a>0) else Decimal(1))
        a_shares = max(Decimal(0),shares-non_a) if (shares is not None and non_a>0) else shares
        bvps = decimal(report.get('bvps'))
        common_equity = (a_shares*bvps if (bvps is not None and a_shares is not None)
                         else equity*a_share_ratio if equity is not None else None)
        csindex_equity = equity*a_share_ratio if equity is not None else None
        eligible = (price is not None and price>0 and shares is not None and shares>0
                    and a_shares is not None and a_shares>0 and equity is not None and common_equity is not None)
        a_market_value = price*a_shares if (price is not None and a_shares is not None) else None
        row = dict(ts_code=code,name=name,industry=industry,is_bank=industry=='银行' if industry else None,
                   classification_source=source,price=str(price) if price is not None else None,
                   price_date=price_date,price_source=price_source,suspension=suspension if price_source=='verified_suspension_last_close' else None,
                   shares=str(shares) if shares is not None else None,capital=capital,
                   a_shares=str(a_shares) if a_shares is not None else None,non_a_shares=str(non_a),
                   a_share_ratio=str(a_share_ratio),bvps=str(bvps) if bvps is not None else None,
                   parent_equity=str(common_equity) if common_equity is not None else None,
                   raw_parent_equity=str(equity) if equity is not None else None,
                   csindex_equity=str(csindex_equity) if csindex_equity is not None else None,
                   period_end=report.get('period_end'),announce_date=report.get('announce_date'),
                   market_value=str(a_market_value) if eligible else None,eligible=eligible)
        rows.append(row)
    return rows,inputs['meta'],excluded


def calculate(root,day):
    root = Path(root)
    from scripts.etl.market_store import publication_lock
    with publication_lock(root/'data/market.db'), closing(sqlite3.connect(root/'data/market.db',timeout=120)) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA)  # idempotent migration, only in ETL
        if 'valid_through' not in {r['name'] for r in conn.execute('PRAGMA table_info(market_aggregate_suspension)')}:
            conn.execute('ALTER TABLE market_aggregate_suspension ADD COLUMN valid_through TEXT')
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            rows,receipts,excluded = collect(conn,root,day)
            publication_signature=publication_fingerprint(conn,day)
            signature = valuation_data.digest([VERSION,day,rows,excluded,receipt_fingerprint(receipts),publication_signature])
            old = conn.execute('SELECT id,payload FROM market_aggregate_run WHERE trade_date=? AND input_signature=?',(day,signature)).fetchone()
            if old:
                conn.execute('INSERT INTO market_aggregate_current VALUES(?,?) ON CONFLICT(trade_date) DO UPDATE SET run_id=excluded.run_id',(day,old['id']))
                return dict(json.loads(old['payload']),unchanged=True)
            all_market = aggregate(rows)
            unknown = [r['ts_code'] for r in rows if r['is_bank'] is None]
            excluding = aggregate([r for r in rows if r['is_bank'] is False])
            if unknown:excluding['pb'] = None
            csindex_all = aggregate_csindex(rows)
            csindex_ex_bank = aggregate_csindex([r for r in rows if r['is_bank'] is False])
            if unknown:csindex_ex_bank['pb'] = None
            stale = [r['ts_code'] for r in rows if r['period_end'] and r['period_end']<valuation_data.minimum_period(day)]
            missing = [r['ts_code'] for r in rows if not r['eligible']]
            warnings = []
            if stale:warnings.append(f'{len(stale)}只使用较旧财报，未静默剔除')
            if unknown:warnings.append(f'{len(unknown)}只银行分类待补齐，剔银行PB暂停发布')
            if missing:warnings.append(f'{len(missing)}只价格、股本或归母权益缺失，整体PB暂停发布')
            status = 'blocked' if all_market['pb'] is None or excluding['pb'] is None else 'warning' if warnings else 'ready'
            confirmed_delisted = [e for e in excluded if e.get('delisting_confirmed') is True]
            excluded_delisting = [e for e in excluded if '未上市' not in (e.get('reason') or '')]
            excluded_unlisted = [e for e in excluded if '未上市' in (e.get('reason') or '')]
            result = dict(trade_date=day,pb=all_market['pb'],pb_excluding_bank=excluding['pb'],
                          all_market=all_market,excluding_bank=excluding,status=status,warnings=warnings,
                          missing_codes=missing,unknown_industry_codes=unknown,stale_financial_codes=stale,
                          calculated_at=datetime.now(timezone.utc).isoformat(),input_signature=signature,
                          source='market_db_daily_aggregate',method=VERSION,financial_cutoff=day,
                          scope='沪深A股（不含B股、H股与北交所），含ST和负净资产；剔除退市整理股',
                          confirmed_delisted=confirmed_delisted,
                          excluded_delisting=excluded_delisting,
                          excluded_unlisted=excluded_unlisted,
                          formula='仅沪深A股收盘价×A股总股本之和 ÷ (A股总股本×每股净资产BVPS)之和（大数投资券商导出口径）',
                          limitation='普通股净资产口径自动剔除优先股与永续债；第二行附中证指数官方口径对照；当前包观察值，非历史PIT回测',
                          csindex=dict(pb=csindex_all['pb'],pb_excluding_bank=csindex_ex_bank['pb'],
                                       all_market=csindex_all,excluding_bank=csindex_ex_bank,
                                       formula='仅沪深A股收盘价×A股总股本之和 ÷ 按A股占比折算的归母净资产之和（剔除负净资产，对齐中证指数V1.1）'),
                          receipts=receipts,point_in_time_safe=False)
            result['publication_signature']=publication_signature
            cursor = conn.execute('INSERT INTO market_aggregate_run(trade_date,input_signature,calculated_at,status,payload) VALUES(?,?,?,?,?)',
                                  (day,signature,result['calculated_at'],status,json.dumps(result,ensure_ascii=False)))
            conn.executemany('INSERT INTO market_aggregate_member VALUES(?,?,?)',
                             ((cursor.lastrowid,r['ts_code'],json.dumps(r,ensure_ascii=False)) for r in rows))
            conn.execute('INSERT INTO market_aggregate_current VALUES(?,?) ON CONFLICT(trade_date) DO UPDATE SET run_id=excluded.run_id',(day,cursor.lastrowid))
            return result


def _number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _fetch_tencent_quotes(symbols):
    """Batched Tencent quote text; injected in tests so the suite stays offline."""
    import urllib.request
    url = 'http://qt.gtimg.cn/q=' + ','.join(symbols)
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=8) as response:
        return response.read().decode('gbk', errors='replace')


CONFIRMED_DELISTED_STATUSES = frozenset({'终止上市', '已退市', '已摘牌', '退市摘牌'})


def _parse_confirmed_delisting(listing_status, delist_raw):
    """严格白名单核验正式摘牌状态与完整日历日期/合法时间戳；拟终止/整理期/非法时间一律返回 None。"""
    status = str(listing_status or '').strip()
    if status not in CONFIRMED_DELISTED_STATUSES:
        return None
    raw = str(delist_raw or '').strip()
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', raw):
        try:
            return date.fromisoformat(raw).isoformat()
        except ValueError:
            return None
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}', raw):
        try:
            return datetime.fromisoformat(raw).date().isoformat()
        except ValueError:
            return None
    return None


def _fetch_eastmoney_industry(ts_code):
    """One Eastmoney industry payload; prefers stable F10 JSON and falls back to push2."""
    import gzip
    import urllib.request
    code, market = ts_code.split('.')
    headers = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://emweb.securities.eastmoney.com/'}

    def _get_json(url):
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=8) as response:
            raw = response.read()
        if raw[:2] == b'\x1f\x8b':
            raw = gzip.decompress(raw)
        return json.loads(raw.decode('utf-8', errors='replace'))

    # F10 CompanySurvey works reliably from containers where push2 resets TLS.
    try:
        f10 = _get_json(f'https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax?code={market}{code}')
        jbzl = (f10.get('jbzl') or [{}])[0]
        parts = [p.strip() for p in str(jbzl.get('EM2016') or '').split('-') if p.strip()]
        listing_status = str(jbzl.get('LISTING_STATE') or jbzl.get('SECURITY_STATUS') or '').strip()
        delist_date = _parse_confirmed_delisting(listing_status, jbzl.get('DELIST_DATE'))
        delisting_confirmed = delist_date is not None
        if parts or delisting_confirmed:
            industry = ('银行' if '银行' in parts else (parts[1] if len(parts) > 1 else parts[0])) if parts else None
            return {'data': {
                'f57': code,
                'f58': jbzl.get('SECURITY_NAME_ABBR'),
                'f127': industry,
                'delist_date': delist_date,
                'listing_status': listing_status,
                'delisting_confirmed': delisting_confirmed,
            }}
    except Exception:
        pass

    secid = f"1.{code}" if market == 'SH' else f"0.{code}"
    return _get_json(f'https://push2.eastmoney.com/api/qt/stock/get?secid={secid}&fields=f57,f58,f127')


def _parse_tencent_lines(text):
    """Map ts_code -> quote fields from qt.gtimg.cn ``v_sh600000="..."`` lines."""
    quotes = {}
    for line in (text or '').splitlines():
        _, _, value = line.partition('=')
        value = value.strip().rstrip(';').strip('"')
        parts = value.split('~')
        if len(parts) < 7:
            continue
        # Official field order is name then code; accept the documented reverse too.
        if re.fullmatch(r'[0-9]{6}', parts[1] or ''):
            code, name = parts[1], (parts[2] or '').strip()
        elif re.fullmatch(r'[0-9]{6}', parts[2] or ''):
            code, name = parts[2], (parts[1] or '').strip()
        else:
            continue
        quotes[f"{code}.{('SH' if code.startswith(('60','68')) else 'SZ')}"] = dict(
            name=name, price=_number(parts[3]), previous=_number(parts[4]),
            volume=_number(parts[6]) or 0,
            suspended=len(parts) > 40 and parts[40].strip().upper() == 'S')
    return quotes


def enrich_missing_metadata(root, day, *, fetch_tencent=None, fetch_eastmoney=None):
    """Best-effort online repair before calculate(); never raises into the job.

    (A) Tracked members missing from today's roster are verified against Tencent
    and stored as dated suspensions. (B) Fresh listings without any industry are
    classified once through Eastmoney. calculate() itself stays fully offline.
    """
    root = Path(root)
    from scripts.etl.market_store import publication_lock
    fetch_tencent = fetch_tencent or _fetch_tencent_quotes
    fetch_eastmoney = fetch_eastmoney or _fetch_eastmoney_industry
    output = dict(verified_suspensions=[], verified_delistings=[], classified_stocks=[], errors=[])
    with publication_lock(root/'data/market.db'), closing(sqlite3.connect(root/'data/market.db', timeout=120)) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA)  # idempotent migration, only in ETL
        if 'valid_through' not in {r['name'] for r in conn.execute('PRAGMA table_info(market_aggregate_suspension)')}:
            conn.execute('ALTER TABLE market_aggregate_suspension ADD COLUMN valid_through TEXT')
        daily = {}
        for row in conn.execute("SELECT payload FROM records WHERE source='daily' AND source_key=?", (day.replace('-', ''),)):
            item = json.loads(row[0])
            if hs_a(item['ts_code']):
                daily[item['ts_code']] = item
        stocks = {r['ts_code']: dict(r) for r in conn.execute('SELECT * FROM market_aggregate_stock WHERE first_seen<=?', (day,))}
        suspensions = {r['ts_code']: dict(r) for r in conn.execute('SELECT * FROM market_aggregate_suspension')}
        delistings = {r['ts_code']: dict(r) for r in conn.execute('SELECT * FROM market_aggregate_delisting')}

        pending = []
        for code, prior in sorted(stocks.items()):
            if not hs_a(code) or code in daily:
                continue
            existing_delist = delistings.get(code)
            if existing_delist and existing_delist.get('effective_date') and str(existing_delist['effective_date'])[:10] <= day:
                continue  # already verified delisted
            suspension = suspensions.get(code)
            if (suspension and suspension['since'] <= day
                    and (not suspension['valid_through'] or day <= suspension['valid_through'])
                    and prior.get('last_seen', '') < suspension['since']):
                continue  # a still-valid verified suspension already covers the day
            pending.append((code, prior))
        for start in range(0, len(pending), 60):
            batch = pending[start:start + 60]
            try:
                quotes = _parse_tencent_lines(fetch_tencent(
                    [f"{code.split('.')[1].lower()}{code.split('.')[0]}" for code, _ in batch]))
            except Exception as exc:
                output['errors'].append(f'tencent_batch_failed:{exc}')
                continue
            with conn:
                for code, prior in batch:
                    try:
                        quote = quotes.get(code)
                        rt_name = quote['name'] if quote else None
                        if rt_name and in_delisting_period(rt_name):
                            # Keep the roster name current so delisting is recognised.
                            conn.execute('UPDATE market_aggregate_stock SET name=? WHERE ts_code=?', (rt_name, code))
                        halted = False
                        if quote:
                            last_close = None
                            old = conn.execute('SELECT close FROM market_raw_daily WHERE ts_code=? ORDER BY trade_date DESC LIMIT 1', (code,)).fetchone()
                            if old:
                                last_close = _number(old['close'])
                            halted = quote['suspended'] or (quote['volume'] == 0 and quote['previous'] is not None
                                                            and quote['previous'] > 0 and last_close is not None
                                                            and abs(quote['previous'] - last_close) <= 0.05)
                        if halted:
                            since = day
                            if prior.get('last_seen'):
                                since = (date.fromisoformat(prior['last_seen']) + timedelta(days=1)).isoformat()
                            conn.execute('''INSERT INTO market_aggregate_suspension(ts_code,since,name,source,valid_through) VALUES(?,?,?,?,?)
                              ON CONFLICT(ts_code) DO UPDATE SET since=excluded.since,
                              name=COALESCE(excluded.name,market_aggregate_suspension.name),
                              source=excluded.source,valid_through=excluded.valid_through''',
                              (code, since, rt_name or prior.get('name'), 'tencent_suspension_verified', day))
                            output['verified_suspensions'].append(code)
                            continue
                        # 未确认停牌且从当日行情清单消失：两层共用严格白名单核验正式摘牌状态与完整日期
                        em_data = (fetch_eastmoney(code) or {}).get('data') or {}
                        delist_iso = _parse_confirmed_delisting(
                            em_data.get('listing_status'),
                            em_data.get('delist_date'),
                        )
                        if delist_iso:
                            conn.execute('''INSERT INTO market_aggregate_delisting(ts_code,effective_date,name,source) VALUES(?,?,?,?)
                              ON CONFLICT(ts_code) DO UPDATE SET effective_date=excluded.effective_date,
                              name=COALESCE(excluded.name,market_aggregate_delisting.name),
                              source=excluded.source''',
                              (code, delist_iso, em_data.get('f58') or rt_name or prior.get('name'), 'eastmoney_f10_delisting_verified'))
                            if delist_iso <= day:
                                output['verified_delistings'].append(code)
                    except Exception as exc:
                        output['errors'].append(f'{code}:{exc}')

        classification = set()
        if (root/'stock_industry_base.csv').exists():
            with (root/'stock_industry_base.csv').open(encoding='utf-8-sig', newline='') as stream:
                classification |= {r['ts_code'] for r in csv.DictReader(stream) if r.get('tdx_l1')}
        seed = root/'config/market_aggregate_metadata.json'
        meta = json.loads(seed.read_text(encoding='utf-8')) if seed.exists() else {}
        for code, item in meta.get('classification', {}).items():
            if isinstance(item, dict) and item.get('industry'):
                classification.add(code)
        classification |= {code for code, row in stocks.items() if row.get('industry')}
        for code in sorted(set(daily) - classification):
            try:
                data = (fetch_eastmoney(code) or {}).get('data') or {}
                industry = str(data.get('f127') or '').strip()
                if not industry:
                    continue
                with conn:
                    conn.execute('''INSERT INTO market_aggregate_stock(ts_code,name,industry,classification_source,first_seen,last_seen)
                      VALUES(?,?,?,?,?,?) ON CONFLICT(ts_code) DO UPDATE SET
                      name=COALESCE(excluded.name,market_aggregate_stock.name),industry=excluded.industry,
                      classification_source=excluded.classification_source,last_seen=excluded.last_seen''',
                      (code, daily[code].get('name'), industry, 'eastmoney_industry_auto', day, day))
                output['classified_stocks'].append(code)
            except Exception as exc:
                output['errors'].append(f'{code}:{exc}')
    return output
