#!/usr/bin/env python3
"""Download official TDX packages into an isolated archive and validation DB."""
import argparse
from datetime import datetime, timedelta
import time
import json
from pathlib import Path
import sys
try:
    from .archive import ArchiveStore, DownloadNotReady, PROJECT, writer_lock, write_json, now
    from .formats import date_key, iso_date, parse_daily_index, parse_financial_index, parse_daily, parse_financial, parse_gbbq
    from .shadow import ShadowStore
except ImportError:
    from archive import ArchiveStore, DownloadNotReady, PROJECT, writer_lock, write_json, now
    from formats import date_key, iso_date, parse_daily_index, parse_financial_index, parse_daily, parse_financial, parse_gbbq
    from shadow import ShadowStore

DAILY_INDEX = 'https://www.tdx.com.cn/tdxonline/down/datadown_dc.html'
FIN_INDEX = 'https://data.tdx.com.cn/tdxfin/gpcw.txt'
GBBQ = 'https://www.tdx.com.cn/products/data/data/dbf/gbbq.zip'


def run(args):
    root = args.root.resolve()
    start, end = date_key(args.start), date_key(args.end)
    if start > end:
        raise ValueError('start must not exceed end')
    report = dict(started_at=now(), start=start, end=end, packages=[], failures=[], not_ready=[],
                  business_acceptance='pending', production_source_changed=False)
    with writer_lock(root):
        archive, shadow = ArchiveStore(root, proxy=args.proxy), ShadowStore(root/'validation/market.db')
        try:
            def fetch(source,key,url,parser,**kw):
                offline = kw.pop('offline',args.offline)
                result = archive.fetch(source,key,url,offline=offline,validator=parser,**kw)
                return result, root/result['local_path']
            indexes = {}
            financial_index_sha = None
            financial_only=getattr(args,'financial_only',False)
            index_jobs=[('financial_index',FIN_INDEX,'.txt',parse_financial_index)]
            if not financial_only:index_jobs.insert(0,('daily_index',DAILY_INDEX,'.html',parse_daily_index))
            for source,url,suffix,parser in index_jobs:
                try:
                    rec,path = fetch(source,'listing',url if args.offline else url+'?check='+str(time.time_ns()),lambda p, parser=parser: parser(p.read_bytes()),suffix=suffix)
                    indexes[source] = parser(path.read_bytes())
                    if source=='financial_index':financial_index_sha=rec['sha256']
                except Exception as exc:
                    if source == 'financial_index' and not financial_only:
                        # 财务清单异常不得阻断当日官方日线与公司行为包采集
                        indexes['financial_index'] = {}
                        report['failures'].append(dict(source='financial_index', key='listing', error=str(exc)))
                        continue
                    raise
            # Probe every weekday, plus any published weekend date. Missing weekdays stay explicit gaps.
            published = set(indexes.get('daily_index',{}))
            day = datetime.strptime(start,'%Y%m%d')
            dates = []
            while day.strftime('%Y%m%d') <= end:
                key = day.strftime('%Y%m%d')
                if day.weekday()<5 or key in published:
                    dates.append(key)
                day += timedelta(days=1)
            explicit = getattr(args,'dates',None)
            if explicit:
                requested = sorted(set(date_key(d) for d in explicit.split(',')))
                if any(d < start or d > end for d in requested):
                    raise ValueError('Explicit date outside start/end bounds')
                dates = requested
            jobs = [('daily',key,f'https://www.tdx.com.cn/products/data/data/g4day/{key}.zip',
                     lambda p,key=key: parse_daily(p,key),
                     dict(offline=True) if not args.recheck_all and key not in dates[-3:] and archive.current('daily',key) else {}) for key in dates if not financial_only]
            for key,entry in sorted(indexes['financial_index'].items()):
                if args.financial_since <= key <= end:
                    jobs.append(('financial',key,'https://data.tdx.com.cn/tdxfin/'+entry['filename']+'?md5='+entry['md5'],
                                 lambda p,key=key: parse_financial(p,key),
                                 dict(expected_md5=entry['md5'],expected_size=entry['bytes'])))
            if not financial_only:jobs.append(('gbbq','current',GBBQ,parse_gbbq,{}))
            for source,key,url,parser,options in jobs:
                try:
                    print(f'{source}/{key}: 检查',flush=True)
                    rec,path = fetch(source,key,url,parser,**options)
                    if shadow.imported(source,key,rec['sha256']):
                        changed = False
                        count = None
                    else:
                        rows,meta = parser(path)
                        changed = shadow.replace(source,key,rec['sha256'],rows,meta)
                        count = len(rows)
                    imp_row = shadow.conn.execute(
                        "SELECT reader_version FROM imports WHERE source=? AND source_key=?",
                        (source, key),
                    ).fetchone()
                    rv = int(imp_row['reader_version']) if (imp_row and imp_row['reader_version'] is not None) else None
                    report['packages'].append(dict(source=source,key=key,sha256=rec['sha256'],
                        reader_version=rv,
                        transfer=rec['transfer'],imported=changed,rows=count))
                except DownloadNotReady as exc:
                    report['not_ready'].append(dict(source=source,key=key,error=str(exc)))
                except Exception as exc:
                    report['failures'].append(dict(source=source,key=key,error=str(exc)))
            candidates = shadow.valuation_candidates(iso_date(end))
            write_json(root/'reports'/f'valuation-{end}.json',candidates)
            report['valuation_candidates'] = len(candidates)
            report['database_check'] = shadow.conn.execute('PRAGMA quick_check').fetchone()[0]
            report['imports'] = [dict(r) for r in shadow.conn.execute('SELECT source,source_key,row_count FROM imports ORDER BY source,source_key')]
            daily_errors=[p for p in report['failures']+report['not_ready'] if p.get('source') not in ('financial','financial_index')]
            financial_packages=[p for p in report['packages'] if p['source']=='financial']
            financial_errors=[p for p in report['failures']+report['not_ready'] if p.get('source') in ('financial','financial_index')]
            report['daily_ok'] = (not financial_only) and (not daily_errors) and report['database_check']=='ok'
            report['financial_ok'] = bool(financial_packages) and (not financial_errors) and report['database_check']=='ok'
            # Publish a separate receipt only after the entire requested financial
            # manifest is imported. Failed or offline checks cannot refresh it.
            if financial_packages and not financial_errors and not args.offline and report['database_check']=='ok' and financial_index_sha:
                import os as _os
                actions=shadow.conn.execute("SELECT sha256,reader_version FROM imports WHERE source='gbbq' AND source_key='current'").fetchone()
                fin_receipt=dict(schema_version=1,
                    checked_at=now(),as_of=iso_date(end),index_sha256=financial_index_sha,
                    gbbq_sha256=actions['sha256'] if actions else None,
                    gbbq_reader_version=int(actions['reader_version']) if (actions and actions['reader_version'] is not None) else None,
                    database_check='ok',packages=financial_packages)
                rt_ver=(_os.environ.get('TDX_RUNTIME_VERSION') or '').strip()
                if rt_ver:
                    fin_receipt['runtime_version']=rt_ver
                write_json(root/'reports/current-financial.json',fin_receipt)
        except Exception as exc:
            report['failures'].append(dict(source='pipeline',error=str(exc)))
            raise
        finally:
            archive.close()
            shadow.close()
            report['finished_at'] = now()
            write_json(root/'reports/latest-run.json',report)
            write_json(root/'reports'/('run-'+report['started_at'].replace(':','').replace('+','_')+'.json'),report)
    print(json.dumps({k:v for k,v in report.items() if k not in ('packages','imports')},ensure_ascii=False,indent=2))
    if financial_only:
        return 1 if (not report.get('financial_ok')) else 0
    return 1 if (not report.get('daily_ok')) else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=PROJECT/'data/tdx_local')
    parser.add_argument('--start',required=True,help='YYYYMMDD; bounded initial daily backfill')
    parser.add_argument('--end',required=True,help='YYYYMMDD; explicit price/announcement cutoff')
    parser.add_argument('--dates',help='Explicit verified trading dates, comma separated; avoids treating holidays as missing files')
    parser.add_argument('--financial-since',type=date_key,default='20241231',help='Manifest periods to check for revisions')
    parser.add_argument('--offline',action='store_true')
    parser.add_argument('--recheck-all',action='store_true',help='Recheck older daily archives for upstream revisions too')
    parser.add_argument('--financial-only',action='store_true',help='Refresh financial packages and receipt without touching daily prices or corporate actions')
    parser.add_argument('--proxy',help='Optional download proxy URL')
    args = parser.parse_args()
    try:
        return run(args)
    except (ValueError,RuntimeError,OSError) as exc:
        print(str(exc),file=sys.stderr)
        return 1

if __name__ == '__main__':
    sys.exit(main())
