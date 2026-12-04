"""Export scoring inputs from current canonical valuations, never legacy EPS/price tables."""
from contextlib import closing
import csv
from datetime import date,timedelta
from decimal import Decimal, localcontext
import json
from pathlib import Path
import sqlite3

from web.backend.services import valuation_data as valuation, production_market
from web.backend.services.local_market import LocalMarketAdapter
from scripts.etl.tdx_sync.repository import LocalRepository


def export(base,db,out,*,include_lows=True):
    with open(base,encoding='utf-8-sig') as stream:rows=list(csv.DictReader(stream))
    with closing(sqlite3.connect(Path(db).resolve().as_uri()+'?mode=ro',uri=True)) as conn:
        conn.row_factory=sqlite3.Row;conn.execute('BEGIN')
        day=production_market.as_of_day();codes=[r['ts_code'] for r in rows]
        inputs=valuation.snapshot(conn,codes,day);results=valuation.results(conn,codes,day)
    fields=['ts_code','name','tdx_l1','tdx_l2','list_date','latest','pb','pe_ttm','pe_is_loss','low_252d','low_252d_date','rise_from_1y_low_pct','snapshot_trade_date','valuation_date','valuation_signature','valuation_source','valuation_pending']
    with LocalRepository(db,canonical=True) as repo, open(out,'w',encoding='utf-8-sig',newline='') as stream:
        repo.official.execute('BEGIN');adapter=LocalMarketAdapter(repo);writer=csv.DictWriter(stream,fieldnames=fields,extrasaction='ignore');writer.writeheader()
        for item in rows:
            code=item['ts_code'];price=inputs['prices'].get(code,{}).get('close');result=results.get(code,{})
            low=None;rise=None
            if include_lows and price and production_market.ordinary(code):
                try:
                    metrics=adapter.reference_metrics(code,day)['data'];low=metrics['low_252d']
                    if low and low>0:
                        with localcontext() as ctx:
                            ctx.prec=28
                            dec_rise=(Decimal(str(price))-Decimal(str(low)))*Decimal('100')/Decimal(str(low))
                            rise=format(dec_rise.normalize(),'f')
                except (ValueError,TypeError,KeyError):pass
            writer.writerow(dict(item,latest=price,pb=result.get('pb'),pe_ttm=result.get('pe_ttm'),pe_is_loss=result.get('pe_status')=='not_applicable',low_252d=low,low_252d_date='',rise_from_1y_low_pct=rise,snapshot_trade_date=day,valuation_date=day if result else '',valuation_signature=result.get('input_signature','') if result else '',valuation_source=valuation.MODEL_VERSION,valuation_pending=not bool(result)))
    return dict(rows=len(rows),as_of=day,source=valuation.MODEL_VERSION)
