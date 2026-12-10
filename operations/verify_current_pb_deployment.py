#!/usr/bin/env python3
"""Read-only verification of current PB, financial basis, score and allocation caps."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import urllib.parse
import urllib.request


def verify(base):
    def get(path):
        with urllib.request.urlopen(base+path,timeout=120) as response:return json.load(response)
    today=datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    accounts=get('/api/accounts-db')['data'];counts=Counter();samples={}
    for account in accounts:
        value=get('/api/analysis/holdings/'+urllib.parse.quote(account['id'],safe=''))
        assert value['status']=='success' and value['current_pb_enabled']
        raw={};totals=defaultdict(float)
        for row in value['holdings']:
            prob=row.get('win_prob')
            raw[row['ts_code']]=round(.03*max(0,2*prob-1),4) if prob is not None else 0
            totals[row['industry']]+=raw[row['ts_code']]
        for row in value['holdings']:
            if row.get('pb_source')!='tdx_financial_current':continue
            counts['current_pb_rows']+=1
            if row['pb'] is None:
                counts[row.get('pb_warning') or 'missing']+=1
                assert row['valuation_actionable'] is False
                assert row['score'] is None and row['win_prob'] is None and row['suggestion'] is None and row['target_weight']==0
            else:
                counts['available']+=1
                assert row['valuation_actionable'] is True
                assert row['pb_bvps']>0 and row['pb_announce_date']<=today
                assert row['pb_package_sha256'] and row['pb_checked_at']
                bvps=row['pb_report_bvps']
                for event in row['pb_adjustments']:
                    assert row['pb_announce_date']<event['date']<=today
                    bvps=(bvps*10-event['cash_per10']+event['rights_price']*event['rights_per10'])/(10+event['bonus_per10']+event['rights_per10'])
                assert abs(bvps-row['pb_bvps'])<1e-7
                pb=row['price']/bvps
                assert abs(row['pb']-round(pb,2))<.00001
                ratio=pb/row['anchor_pb']
                prob=.5 if ratio>=1 else .95 if ratio<=.4 else round(.95-(ratio-.4)/.6*.45,4)
                assert abs(row['win_prob']-prob)<1e-6
                assert abs(row['score']-round(prob*100,1))<1e-6
                scale=min(1,.05/totals[row['industry']]) if totals[row['industry']]>0 else 1
                assert abs(row['target_weight']-raw[row['ts_code']]*scale)<1e-8
            if row['ts_code'] in ('000926.SZ','002146.SZ','600219.SH','000039.SZ','600894.SH','600157.SH'):
                samples[row['ts_code']]={k:row.get(k) for k in ('price','pb','pb_bvps','pb_report_bvps','pb_period_end','pb_announce_date','pb_basis','pb_warning','score')}
    return dict(passed=True,account_count=len(accounts),counts=dict(counts),samples=samples)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url',default='http://127.0.0.1:8080')
    parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    result=verify(args.base_url);args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(result,ensure_ascii=False))
