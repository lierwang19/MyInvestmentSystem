"""Targeted source cross-checks; normalized evidence is stored only in market.db."""
from contextlib import closing
from datetime import datetime
from pathlib import Path
import hashlib,json,sqlite3
from concurrent.futures import ThreadPoolExecutor,as_completed
from web.backend.services import valuation_data as data,production_market as market
from scripts.etl.tdx_sync.sina_capital import parse as parse_sina

PROVIDERS={'indicator':'tushare.fina_indicator','balance':'tushare.balancesheet','income':'tushare.income','express':'tushare.express','capital_daily':'tushare.daily_basic','capital_sina':'sina.capital_structure'}


def publish(root,items):
    records=[]
    for code,kind,observed,payload in items:
        if not market.ordinary(code) or kind not in PROVIDERS:raise ValueError('Unsupported valuation evidence')
        stamp=datetime.fromisoformat(observed)
        if stamp.tzinfo is None or stamp>market.sh_now():raise ValueError('Invalid evidence observation timestamp')
        if any(r.get('ts_code')!=code for r in payload.get('records',[])):raise ValueError('Evidence stock mismatch')
        records.append((code,kind,PROVIDERS[kind],observed,json.dumps(payload,ensure_ascii=False),data.digest(payload)))
    with closing(sqlite3.connect(Path(root)/'data/market.db',timeout=120)) as c,c:
        c.executescript(data.SCHEMA)
        c.executemany('INSERT OR REPLACE INTO market_valuation_evidence VALUES(?,?,?,?,?,?)',records)
    return len(records)


def collect(root,day,scope='universe'):
    import tushare as ts,requests
    from web.backend.api.settings import get_setting_value
    from web.backend.services.data_maintenance import targets
    root=Path(root);basis=market.sh_now().date().isoformat()
    with closing(sqlite3.connect(root/'data/market.db',timeout=30)) as c:
        c.row_factory=sqlite3.Row;codes=targets(root,scope,c,day);inputs=data.snapshot(c,codes,day)
    from web.backend.services import canonical_valuation,current_pb
    bases=current_pb.financials(codes,as_of=inputs['financial_as_of'])
    computed={s:canonical_valuation.evaluate(inputs,s,day,bases.get(s,{})) for s in codes}
    pending={s:r for s,r in computed.items() if r['pb_status'] not in ('verified','not_applicable','unmatched','no_trade','stale_financial') or r['pe_status'] not in ('verified','not_applicable','unmatched','no_trade','stale_financial')}
    if not pending:return dict(evidence_rows=0,targets=0,errors={})
    token=get_setting_value('tushare_token','');pro=ts.pro_api(token) if token else None
    items=[];errors={}
    def frame_records(api,stock,fields):
        if pro is None:raise ValueError('Tushare token unavailable for independent financial verification')
        return json.loads(getattr(pro,api)(ts_code=stock,start_date='20250101',fields=fields).to_json(orient='records'))
    def fetch(stock,row):
        result=[];failed={};observed=market.sh_now().isoformat()
        if row['pb_status'] not in ('verified','not_applicable'):
            for kind,api,fields in [
                ('indicator','fina_indicator','ts_code,ann_date,end_date,bps,eps,update_flag'),
                ('balance','balancesheet','ts_code,ann_date,f_ann_date,end_date,total_hldr_eqy_exc_min_int,total_share,oth_eqt_tools,oth_eqt_tools_p_shr,treasury_share,update_flag,report_type')]:
                try:result.append((stock,kind,observed,dict(records=frame_records(api,stock,fields))))
                except Exception as exc:failed[kind]=str(exc)[:160]
        if row['pe_status'] in ('basis_mismatch','pending_reference'):
            for kind,fields in [('income','ts_code,ann_date,f_ann_date,end_date,n_income_attr_p,update_flag,report_type'),('express','ts_code,ann_date,end_date,n_income,bps')]:
                try:result.append((stock,kind,observed,dict(records=frame_records(kind,stock,fields))))
                except Exception as exc:failed[kind]=str(exc)[:160]
        if row['pe_status']=='pending_capital_validation' or row['pb_status'] not in ('verified','not_applicable'):
            try:
                url='https://vip.stock.finance.sina.com.cn/corp/go.php/vCI_StockStructure/stockid/'+stock[:6]+'.phtml'
                response=requests.get(url,timeout=15,headers={'User-Agent':'Mozilla/5.0'});response.raise_for_status();blob=response.content
                if len(blob)>2*1024*1024:raise ValueError('Oversized capital page')
                parsed=parse_sina(blob,stock);sha=hashlib.sha256(blob).hexdigest();raw=root/'data/data_center/capital_evidence/raw';raw.mkdir(parents=True,exist_ok=True);(raw/(stock+'-'+sha+'.html')).write_bytes(blob)
                result.append((stock,'capital_sina',observed,dict(records=parsed,url=url,archive_sha256=sha)))
            except Exception as exc:failed['capital_sina']=str(exc)[:160]
        return stock,result,failed
    # Bounded source concurrency, without changing the scheduler or credentials.
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures=[pool.submit(fetch,s,r) for s,r in pending.items()]
        for future in as_completed(futures):
            stock,rows,failed=future.result();items.extend(rows)
            if failed:errors[stock]=failed
    if pro:
        try:
            rows=json.loads(pro.daily_basic(trade_date=day.replace('-',''),fields='ts_code,trade_date,total_share').to_json(orient='records'));stamp=market.sh_now().isoformat()
            for row in rows:
                if row['ts_code'] in pending and data.positive(row.get('total_share')):items.append((row['ts_code'],'capital_daily',stamp,dict(records=[dict(ts_code=row['ts_code'],trade_date=row['trade_date'],total_shares=row['total_share']*10000)])))
        except Exception as exc:errors['capital_daily']=str(exc)[:160]
    return dict(targets=len(pending),evidence_rows=publish(root,items),errors=errors)
