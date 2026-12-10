"""Verify a dated mismatch plan using bounded parallel official downloads."""
import argparse
from concurrent.futures import ThreadPoolExecutor,as_completed
from collections import Counter
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from scripts.etl.tdx_sync.archive import ArchiveStore,write_json
from scripts.etl.tdx_sync.formats import date_key,parse_daily
from scripts.tools.verify_tdx_historical_daily import verify


def classify_verification(expected,evidence):
    if not evidence or not evidence.get('official'):return 'verification_unavailable'
    official=evidence['official']
    if official['status']!='traded':return 'official_no_trade_conflict'
    local=abs(official['close']-expected['local_close'])<=.01000001
    production=abs(official['close']-expected['production_close'])<=.01000001
    if local and not production:return 'official_confirms_local_raw'
    if production and not local:return 'official_confirms_production'
    return 'both_match_within_tolerance' if local and production else 'neither_matches'


def fetch(root,day):
    store=ArchiveStore(root/'archives',timeout=20,attempts=1)
    key=date_key(day)
    try:
        rec=store.fetch('historical_daily',key,f'https://www.tdx.com.cn/products/data/data/g4day/{key}.zip',validator=lambda path:parse_daily(path,key))
        return dict(date=day,ok=True,sha256=rec['sha256'])
    except Exception as exc:return dict(date=day,ok=False,error=str(exc))
    finally:store.close()


def run(plan_path,root):
    plan=json.loads(Path(plan_path).read_text())
    downloads=[]
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs=[pool.submit(fetch,root,day) for day in plan['dates']]
        for job in as_completed(jobs):
            downloads.append(job.result())
            if len(downloads)%10==0:print(f'Official archives checked: {len(downloads)}/{len(jobs)}',flush=True)
    write_json(root/'unexplained-downloads.json',downloads)
    report=verify(root,'data/tdx_local/validation/market.db','data/tdx_local/history/history.sqlite',
                  'data/market.db',sorted(plan['dates']),plan['dates'],offline=True)
    confirmed={(p['date'],r['ts_code']):r for p in report['packages'] if p['status']=='available' for r in p['comparisons']}
    counts=Counter();findings=[]
    for expected in plan['expected']:
        row=confirmed.get((expected['date'],expected['ts_code']))
        kind=classify_verification(expected,row)
        counts[kind]+=1
        findings.append(dict(expected=expected,result=kind,evidence=row))
    result=dict(targets=len(plan['expected']),packages=len(plan['dates']),summary=dict(counts),
                production_written=False,findings=findings)
    write_json(root/'unexplained-verification.json',result)
    print(dict(targets=result['targets'],packages=result['packages'],summary=result['summary']),flush=True)
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan',type=Path,default=Path('output/tdx-historical-official-review/unexplained-plan.json'))
    parser.add_argument('--root',type=Path,default=Path('output/tdx-historical-official-review'))
    args=parser.parse_args();result=run(args.plan,args.root)
    raise SystemExit(0 if result['summary'].get('official_confirms_local_raw',0)==result['targets'] else 1)
