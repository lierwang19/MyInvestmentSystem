#!/usr/bin/env python3
"""Official-first, independent desktop observation. Never switches production data sources."""
import argparse
from collections import defaultdict
from datetime import date,datetime,time,timedelta
import hashlib
import json
import math
import os
import re
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
import time as clock
import uuid
from zoneinfo import ZoneInfo

CODE_ROOT=Path(__file__).resolve().parents[2]
PROJECT=Path(os.environ.get('MIS_PROJECT_ROOT') or CODE_ROOT)
sys.path.insert(0,str(CODE_ROOT))
sys.path.insert(0,str(CODE_ROOT/'scripts/etl'))
sys.path.insert(0,str(CODE_ROOT/'scripts/tools/tdx_desktop'))
try:
    import fcntl
except ImportError:
    from web.backend import file_lock as fcntl
from tdx_sync.archive import write_json,protect_database
try:
    from tdx_notifications import enqueue
except ImportError:
    enqueue = None

CST=ZoneInfo('Asia/Shanghai')


def stamp():return datetime.now(CST).isoformat(timespec='seconds')


class TradingCalendar:
    def __init__(self,path):self.data=json.loads(Path(path).read_text(encoding='utf-8'))
    def is_session(self,day):
        spec=self.data['years'].get(str(day.year))
        if spec is None:raise ValueError(f'Unverified trading calendar year: {day.year}')
        return day.weekday()<5 and not any(a<=day.isoformat()<=b for a,b in spec['closed_ranges'])
    def sessions(self,start,end):
        result=[]
        while start<=end:
            if self.is_session(start):result.append(start)
            start+=timedelta(days=1)
        return result
    def latest_completed(self,now):
        now=now.astimezone(CST)
        day=now.date() if now.time()>=time(16,30) else now.date()-timedelta(days=1)
        for _ in range(40):
            if self.is_session(day):return day
            day-=timedelta(days=1)
        raise ValueError('No completed session within calendar bounds')


def load_config(path):
    c=json.loads(Path(path).read_text(encoding='utf-8'))
    if c['primary_channel']!='official' or c['automatic_source_switch'] or c['production_writes']:
        raise ValueError('Observation policy requires official primary, no auto switch and no production writes')
    for key in ['root','official_root']:
        resolved=(PROJECT/c[key]).resolve()
        if not resolved.is_relative_to((PROJECT/'data').resolve()):raise ValueError('Data roots must stay inside project data/')
        if resolved==(PROJECT/'data').resolve():raise ValueError('Use an isolated subdirectory')
    return c


class Ledger:
    def __init__(self,root):
        self.root=Path(root);self.root.mkdir(parents=True,exist_ok=True)
        path=self.root/'observation.sqlite';protect_database(path)
        self.db=sqlite3.connect(path);self.db.row_factory=sqlite3.Row
        self.db.executescript('''CREATE TABLE IF NOT EXISTS runs(
            id TEXT PRIMARY KEY,channel TEXT NOT NULL,target_date TEXT NOT NULL,
            started_at TEXT NOT NULL,finished_at TEXT,status TEXT NOT NULL,
            capture_ok INTEGER,elapsed_seconds REAL,rows INTEGER,output TEXT NOT NULL,
            detail TEXT,baseline INTEGER NOT NULL DEFAULT 0,reconciled_at TEXT);
            CREATE INDEX IF NOT EXISTS runs_date ON runs(target_date,channel,started_at);
            CREATE TABLE IF NOT EXISTS operator_events(id INTEGER PRIMARY KEY,created_at TEXT,target_date TEXT,channel TEXT,note TEXT);
            CREATE TABLE IF NOT EXISTS run_progress(run_id TEXT PRIMARY KEY,updated_at TEXT,stage TEXT,message TEXT);''')
    def start(self,key,channel,day,output,baseline):
        with self.db:self.db.execute('INSERT INTO runs(id,channel,target_date,started_at,status,output,baseline) VALUES(?,?,?,?,?,?,?)',
            (key,channel,day,stamp(),'running',str(output),int(baseline)))
    def finish(self,key,status,capture_ok,elapsed,rows,detail):
        with self.db:self.db.execute('UPDATE runs SET finished_at=?,status=?,capture_ok=?,elapsed_seconds=?,rows=?,detail=? WHERE id=?',
            (stamp(),status,int(capture_ok),elapsed,rows,json.dumps(detail,ensure_ascii=False),key))
    def progress(self,key,stage,message):
        with self.db:self.db.execute('INSERT OR REPLACE INTO run_progress VALUES(?,?,?,?)',(key,stamp(),stage,message))
    def summarize(self,config,now=None):
        runs=[dict(r) for r in self.db.execute('SELECT * FROM runs ORDER BY started_at,rowid')]
        notes=[dict(r) for r in self.db.execute('SELECT * FROM operator_events WHERE target_date>=?',(config['start_date'],))]
        metrics={};alerts=[]
        now=(now or datetime.now(CST)).astimezone(CST)
        calendar=TradingCalendar(PROJECT/config['calendar'])
        for channel in ['official','desktop']:
            eligible=[r for r in runs if r['channel']==channel and not r['baseline'] and r['status'] not in ('running','skipped')]
            latest={r['target_date']:r for r in eligible}
            first={}
            for row in eligible:first.setdefault(row['target_date'],row)
            cutoff=now.date() if now.time()>=time.fromisoformat(config[channel+'_time']) else now.date()-timedelta(days=1)
            expected=[];calendar_error=None
            try:expected=[d.isoformat() for d in calendar.sessions(date.fromisoformat(config['start_date']),cutoff)]
            except ValueError as exc:calendar_error=str(exc)
            days=sorted([r for d,r in latest.items() if d in expected],key=lambda r:r['target_date'])
            running={r['target_date'] for r in runs if r['channel']==channel and r['status']=='running'}
            missing=sorted(set(expected)-set(latest)-running)
            denominator=len(expected)
            assisted_dates={n['target_date'] for n in notes if n['channel']==channel}
            first_passed=sum(first[d]['status']=='passed' for d in expected if d in first)
            assisted_passed=sum(r['status']=='passed' and r['target_date'] in assisted_dates for r in days)
            unassisted_passed=sum(r['status']=='passed' and r['target_date'] not in assisted_dates for r in days)
            if calendar_error:alerts.append(dict(channel=channel,status='calendar_unavailable',error=calendar_error))
            if missing:alerts.append(dict(channel=channel,status='missed_schedule',dates=missing))
            durations=sorted(r['elapsed_seconds'] for r in days if r['elapsed_seconds'] is not None)
            metrics[channel]=dict(attempts=len(eligible),trading_days=denominator,recorded_days=len(days),missing_days=missing,running_days=sorted(running),calendar_verified=not bool(calendar_error),manual_interventions=sum(n["channel"]==channel for n in notes),
                capture_success_days=sum(bool(r['capture_ok']) for r in days),
                validated_days=sum(r['status']=='passed' for r in days),
                first_attempt_validated_days=first_passed,
                first_attempt_validation_success_rate=first_passed/denominator if denominator and not calendar_error else None,
                assisted_validated_days=assisted_passed,unassisted_validated_days=unassisted_passed,
                pending_days=sum(r['status']=='pending_comparison' for r in days),
                capture_success_rate=sum(bool(r['capture_ok']) for r in days)/denominator if denominator and not calendar_error else None,
                validation_success_rate=sum(r['status']=='passed' for r in days)/denominator if denominator and not calendar_error else None,
                median_seconds=statistics.median(durations) if durations else None,
                p95_seconds=durations[min(len(durations)-1,math.ceil(len(durations)*.95)-1)] if durations else None,
                failed_attempts=sum(r['status'] in ('failed','difference') for r in eligible),
                latest=days[-1] if days else None)
            for r in sorted(days,key=lambda x:x['target_date'])[-3:]:
                if r['status']!='passed':alerts.append(dict(channel=channel,date=r['target_date'],status=r['status'],output=r['output']))
                detail=json.loads(r['detail'] or '{}')
                if detail.get('financial_differences'):
                    alerts.append(dict(channel=channel,date=r['target_date'],status='financial_difference',count=detail['financial_differences'],output=r['output']))
        today=now.date().isoformat()
        active=[dict(r) for r in self.db.execute("SELECT r.channel,r.target_date,p.updated_at,p.stage,p.message FROM runs r LEFT JOIN run_progress p ON r.id=p.run_id WHERE r.status='running' ORDER BY r.started_at")]
        report=dict(active_runs=active,generated_at=stamp(),primary_channel='official',automatic_source_switch=False,production_written=False,
            observation_start=config['start_date'],first_review_date=config['first_review_date'],second_review_date=config['second_review_date'],
            first_review_due=today>=config['first_review_date'],second_review_due=today>=config['second_review_date'],metrics=metrics,alerts=alerts)
        write_json(self.root/'reports/latest.json',report);write_json(self.root/'reports/alerts.json',alerts)
        lines=['# 通达信双通道试运行','',f'更新时间：{report["generated_at"]}',
               '','官网主通道；桌面独立观察。不自动切源，不写生产库。','',
               '| 通道 | 应运行交易日 | 首试通过 | 最终通过 | 介入后通过 | 待对照 | 失败尝试 | 中位耗时（秒） |',
               '|---|---:|---:|---:|---:|---:|---:|---:|']
        for name,m in metrics.items():lines.append(f'| {name} | {m["trading_days"]} | {m["first_attempt_validated_days"]} | {m["validated_days"]} | {m["assisted_validated_days"]} | {m["pending_days"]} | {m["failed_attempts"]} | {m["median_seconds"] if m["median_seconds"] is not None else "—"} |')
        if active:
            lines+=['','## 当前进度','']
            for a in active:lines.append(f'- {a["channel"]} {a["target_date"]}：{a["message"] or "准备中"}（{a["updated_at"] or "刚启动"}）')
        lines+=['',f'首次评估：{config["first_review_date"]}；第二次评估：{config["second_review_date"]}。到期提示评估，不自动切源或停采。',
                '',f'近期需关注项：{len(alerts)}，详见 alerts.json；失败及重试均保留在 observation.sqlite。',
                '', '成功率分母为应运行的交易日（包含漏跑），按日期去重；最终通过可含重试，首试通过与记录介入的通过日另列。attempts/failed_attempts 保留重试次数，基线不计正式成功率。']
        (self.root/'reports/latest.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
        return report
    def close(self):self.db.close()


def daily_rows(path,day):
    if not path.exists():return 0
    c=sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro',uri=True)
    try:return c.execute('SELECT count(*) FROM daily_price WHERE trade_date=?',(day,)).fetchone()[0]
    finally:c.close()


def financial_comparison(desktop,official,output):
    if not desktop.exists() or not official.exists():return 0
    def read(path):
        c=sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro',uri=True)
        try:return {(row['ts_code'],key):row for key,payload in c.execute("SELECT source_key,payload FROM records WHERE source='financial'") for row in [json.loads(payload)]}
        finally:c.close()
    a,b=read(desktop),read(official);common=a.keys()&b.keys()
    different=[k for k in common if a[k]!=b[k]]
    write_json(output/'financial-comparison.json',dict(common=len(common),different=len(different),
        desktop_only=len(a.keys()-b.keys()),official_only=len(b.keys()-a.keys()),examples=different[:30],
        note='Version and collection-time differences are recorded, never resolved by silently choosing the closest valuation.'))
    return len(different)


def reconcile(ledger,reference):
    for row in ledger.db.execute("SELECT id,target_date,output,detail FROM runs WHERE channel='desktop' AND status='pending_comparison'").fetchall():
        if not daily_rows(reference,row['target_date']):continue
        output=Path(row['output'])
        if not output.resolve().is_relative_to(ledger.root.resolve()):continue
        archive=json.loads((output/'source/archive.json').read_text(encoding='utf-8'))
        from validate_snapshot import validate
        result=validate(Path(archive['LocalPath']),reference,output,row['target_date'])
        detail=json.loads(row['detail'] or '{}');detail['reconciled']=True
        detail['financial_differences']=financial_comparison(output/'validation/market.db',reference,output) if result['passed'] else 0
        write_json(output/'reconciliation.json',dict(at=stamp(),passed=result['passed']))
        with ledger.db:ledger.db.execute('UPDATE runs SET status=?,detail=?,reconciled_at=? WHERE id=?',
            ('passed' if result['passed'] else 'difference',json.dumps(detail,ensure_ascii=False),stamp(),row['id']))


def _production_market_max_date(project_root: Path):
    """Read-only probe of data/market.db market_raw_daily to find the latest complete raw trading date."""
    mdb = (project_root / 'data/market.db').resolve()
    if not mdb.is_file() or mdb.stat().st_size == 0:
        return None
    try:
        conn = sqlite3.connect(f'{mdb.as_uri()}?mode=ro', uri=True, timeout=5)
    except sqlite3.Error:
        return None
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if 'market_raw_daily' not in tables:
            return None
        recent = conn.execute(
            "SELECT DISTINCT trade_date FROM market_raw_daily ORDER BY trade_date DESC LIMIT 10"
        ).fetchall()
        for row in recent:
            raw_d = row[0]
            if not raw_d:
                continue
            cnt = int(conn.execute("SELECT COUNT(*) FROM market_raw_daily WHERE trade_date=?", (raw_d,)).fetchone()[0] or 0)
            if cnt >= 1000:
                try:
                    return date.fromisoformat(str(raw_d)[:10])
                except ValueError:
                    continue
        return None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def plan(config,channel,day,baseline=False,full_backfill=False):
    calendar=TradingCalendar(PROJECT/config['calendar'])
    official=(PROJECT/config['official_root']).resolve();reference=official/'validation/market.db'
    if not calendar.is_session(day):return dict(channel=channel,date=day.isoformat(),skip='non_trading_day')
    if day.isoformat()<config['start_date'] and not baseline:return dict(channel=channel,date=day.isoformat(),skip='before_observation_start')
    dates=[day]
    if channel=='official' and not baseline:
        cfg_start=date.fromisoformat(config['start_date'])
        imported=set()
        if reference.exists():
            c=sqlite3.connect(f'{reference.resolve().as_uri()}?mode=ro',uri=True)
            try:imported={r[0] for r in c.execute("SELECT source_key FROM imports WHERE source='daily'")}
            finally:c.close()
        prod_max=None if full_backfill else _production_market_max_date(PROJECT)
        if prod_max is not None:
            if prod_max>=day:
                dates=[day]
            else:
                effective_start=max(cfg_start,prod_max)
                sessions=calendar.sessions(effective_start,day)
                dates=sorted({d for d in sessions if d.strftime('%Y%m%d') not in imported}|{day})
        else:
            sessions=calendar.sessions(cfg_start,day)
            dates=sorted({d for d in sessions if d.strftime('%Y%m%d') not in imported}|set(sessions[-3:]))
    return dict(channel=channel,date=day.isoformat(),dates=[d.strftime('%Y%m%d') for d in dates],
        primary_channel='official',automatic_source_switch=False,production_written=False)


def progress_message(line):
    try:
        item=json.loads(line)
    except ValueError:
        return ('download',line[:240]) if re.match(r'^(daily|financial|gbbq)/[a-zA-Z0-9]+: ',line) else None
    stage=item.get('stage') if isinstance(item,dict) else None
    if stage in ('daily_status','financial_status'):return stage,str(item.get('Status',''))[:240]
    if stage=='financial_packages':return stage,f"财务包：{item.get('total',0)} 个，需更新 {item.get('needs_update',0)} 个"
    if stage=='daily_completed':return stage,'日线下载完成'
    if stage=='financial_up_to_date':return stage,'财务均为最新，跳过下载'
    if stage=='validation':return stage,'校验通过' if item.get('passed') else '校验未通过或待官网对照'
    if stage in ('failed','cleanup_failed'):return stage,'采集或恢复选项发生异常，详见日志'
    return None


def queue_notice(config,root,key,channel,day,kind,text,baseline=False):
    if baseline or enqueue is None or not config.get('notifications',{}).get('enabled'):return
    label='官网主通道' if channel=='official' else '桌面观察通道'
    try:enqueue(root,key+'/'+kind, f'【投资数据采集 · {label}】\n交易日：{day}\n'+text,kind='progress' if kind.startswith('progress') else kind)
    except Exception as exc:write_json(Path(root)/'reports/notification-error.json',{'at':stamp(),'type':type(exc).__name__})


def run_logged(command,output,ledger,key,config,channel,day,baseline,timeout):
    started=clock.monotonic();last_notice=started;sequence=0;last_message='启动采集'
    log_path=output/'process.log'
    with log_path.open('w',encoding='utf-8',errors='replace') as log, log_path.open('r',encoding='utf-8',errors='replace') as reader:
        popen_kwargs={'cwd':PROJECT,'stdout':log,'stderr':subprocess.STDOUT}
        if sys.platform=='win32':
            popen_kwargs['creationflags']=getattr(subprocess,'CREATE_NO_WINDOW',0)
        process=subprocess.Popen(command,**popen_kwargs)
        partial=''
        try:
            while True:
                chunk=reader.read()
                if chunk:
                    partial+=chunk
                    lines=partial.split('\n');partial=lines.pop()
                    for line in lines:
                        status=progress_message(line.strip())
                        if status:
                            stage,last_message=status
                            ledger.progress(key,stage,last_message);ledger.summarize(config)
                elapsed=clock.monotonic()-started
                if channel=='desktop' and clock.monotonic()-last_notice>=max(60,int(config.get('notifications',{}).get('progress_interval_seconds',300))):
                    sequence+=1;last_notice=clock.monotonic()
                    queue_notice(config,ledger.root,key,channel,day,'progress-'+str(sequence),f'已运行约 {int(elapsed/60)} 分钟。\n'+last_message,baseline)
                code=process.poll()
                if code is not None:
                    tail=reader.read()
                    for line in (partial+tail).splitlines():
                        status=progress_message(line.strip())
                        if status:ledger.progress(key,*status)
                    return subprocess.CompletedProcess(command,code)
                if elapsed>timeout:
                    process.kill();process.wait();raise TimeoutError('Observation subprocess exceeded its deadline')
                clock.sleep(2)
        finally:
            if process.poll() is None:process.kill();process.wait()


def run_channel(config,channel,day,baseline=False,full_backfill=False):
    root=(PROJECT/config['root']).resolve();root.mkdir(parents=True,exist_ok=True)
    with (root/(channel+'.lock')).open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise RuntimeError(f'{channel} observation already running')
        ledger=Ledger(root);key=channel+'-'+datetime.now(CST).strftime('%Y%m%dT%H%M%S')+'-'+uuid.uuid4().hex[:8]
        output=root/'runs'/key;output.mkdir(parents=True)
        ledger.start(key,channel,day.isoformat(),output,baseline);started=clock.monotonic()
        ledger.progress(key,'preparing','准备运行');ledger.summarize(config)
        status='failed';capture=False;rows=0;detail={}
        try:
            runtime_files=[Path(__file__),PROJECT/'config/tdx_observation.json',PROJECT/'config/tdx_trading_calendar.json']
            runtime_files+=sorted((CODE_ROOT/'scripts/tools/tdx_desktop').glob('*.py'))
            runtime_files+=sorted((CODE_ROOT/'scripts/tools/tdx_desktop').glob('*.ps1'))
            runtime_files+=sorted((CODE_ROOT/'scripts/etl/tdx_sync').glob('*.py'))
            runtime_files+=sorted((CODE_ROOT/'scripts/etl/tdx_sync').glob('*.hex'))
            def _rel_label(p: Path) -> str:
                for base in (PROJECT, CODE_ROOT):
                    try:
                        return str(p.relative_to(base))
                    except ValueError:
                        continue
                return p.name
            write_json(output/'runtime.json',{_rel_label(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in runtime_files if p.is_file()})
            if (CODE_ROOT/'manifest.json').is_file():
                write_json(output/'release.json',dict(version=CODE_ROOT.name,
                    manifest_sha256=hashlib.sha256((CODE_ROOT/'manifest.json').read_bytes()).hexdigest()))
            write_json(output/'policy.json',config)
            selected=plan(config,channel,day,baseline,full_backfill=full_backfill);write_json(output/'plan.json',selected)
            if selected.get('skip'):
                status='skipped';detail=selected;return 0
            official=(PROJECT/config['official_root']).resolve();reference=official/'validation/market.db'
            if channel=='official':
                dates=selected['dates']
                command=[sys.executable,str(CODE_ROOT/'scripts/etl/tdx_sync/sync_official.py'),
                    '--root',str(official),'--start',dates[0],'--end',dates[-1],'--dates',','.join(dates),
                    '--financial-since',config['financial_since']]
            else:
                command=[sys.executable,str(CODE_ROOT/'scripts/tools/tdx_desktop/run_once.py'),
                    '--output',str(output),'--date',day.strftime('%Y%m%d'),'--reference',str(reference),'--allow-pending-reference']
                if config.get('independent_postclose',False):command.append('--independent-postclose')
            queue_notice(config,root,key,channel,day.isoformat(),'start','采集已启动。',baseline)
            completed=run_logged(command,output,ledger,key,config,channel,day.isoformat(),baseline,3000 if channel=='desktop' else 1800)
            detail['exit_code']=completed.returncode
            runtime_ver=(os.environ.get('TDX_RUNTIME_VERSION') or '').strip()
            if channel=='official':
                source=official/'reports/latest-run.json'
                report=json.loads(source.read_text(encoding='utf-8')) if source.exists() else {}
                if runtime_ver:
                    report['runtime_version']=runtime_ver
                write_json(output/'source-report.json',report)
                rows=daily_rows(reference,day.isoformat());capture=completed.returncode==0
                status='passed' if capture and rows else 'failed'
                detail['failures']=report.get('failures',[]);detail['not_ready']=report.get('not_ready',[])
                if rows:reconcile(ledger,reference)
            else:
                source=output/'run.json';report=json.loads(source.read_text(encoding='utf-8')) if source.exists() else {}
                if runtime_ver:
                    report['runtime_version']=runtime_ver
                    write_json(source,report)
                    val_rep_path=output/'validation-report.json'
                    if val_rep_path.is_file():
                        val_rep=json.loads(val_rep_path.read_text(encoding='utf-8'))
                        val_rep['runtime_version']=runtime_ver
                        write_json(val_rep_path,val_rep)
                rows=report.get('daily_rows',0)
                capture=bool(report.get('collected') and report.get('self_valid') and report.get('settings_restored'))
                if report.get('passed') and completed.returncode==0:status='passed'
                elif capture and report.get('pending_reference'):status='pending_comparison'
                elif capture:status='difference'
                detail['run']=report
                detail['financial_differences']=financial_comparison(output/'validation/market.db',reference,output) if status=='passed' else 0
            return 0 if status in ('passed','pending_comparison') else 1
        except Exception as exc:
            detail['error']=str(exc);write_json(output/'error.json',detail);return 1
        finally:
            ledger.finish(key,status,capture,clock.monotonic()-started,rows,detail)
            write_json(output/'result.json',dict(id=key,status=status,capture_ok=capture,rows=rows,detail=detail))
            ledger.summarize(config)
            if status!='skipped':
                text={'passed':'采集完成，日线校验通过。','pending_comparison':'采集完成，待官网参考恢复后对照。','difference':'采集完成，但数据存在差异，请查看报告。','failed':'本次任务未完整通过，请查看项目日报和日志。'}.get(status,status)
                if detail.get('financial_differences'):text+=f'\n财务字段对照差异：{detail["financial_differences"]} 项，需核对版本。'
                desktop_run=detail.get('run',{})
                if desktop_run.get('daily_missing_count'):
                    samples=[s['ts_code'] for s in desktop_run.get('daily_missing_samples',[]) if re.fullmatch(r'[0-9]{6}\.(SH|SZ|BJ)',s.get('ts_code',''))]
                    text+=f'\n日线缺股：{desktop_run["daily_missing_count"]} 只'+('（'+', '.join(samples[:5])+'）' if samples else '')+'。不豁免、不混入其他通道。'
                capital=detail.get('run',{}).get('capital',{})
                if capital.get('status')=='observed':text+=f'\n股本缓存：留档 {capital["rows"]} 条（生效日期待验收）。'
                elif capital.get('status')=='failed':text+='\n股本缓存留档失败；日线校验结果独立保留。'
                try:queue_notice(config,root,key,channel,day.isoformat(),'complete',text+f'\n日线记录：{rows}\n耗时：{int(clock.monotonic()-started)} 秒。\n官网下载仍为主通道，不自动切源。',baseline)
                except Exception as exc:write_json(output/'notification-error.json',{'type':type(exc).__name__})
            ledger.close()
            print(json.dumps(dict(id=key,status=status,output=str(output)),ensure_ascii=False))


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=['run','report','note'])
    p.add_argument('--config',type=Path,default=PROJECT/'config/tdx_observation.json')
    p.add_argument('--channel',choices=['official','desktop']);p.add_argument('--date',type=date.fromisoformat)
    p.add_argument('--message',help='Manual operator event for action note')
    p.add_argument('--dry-run',action='store_true');p.add_argument('--baseline',action='store_true')
    p.add_argument('--no-notify',action='store_true',help='Disable notifications for this run')
    p.add_argument('--full-backfill',action='store_true',help='Ignore market.db watermark and check full observation range for gaps')
    args=p.parse_args();config=load_config(args.config)
    if args.no_notify or os.environ.get('TDX_DISABLE_NOTIFICATIONS', '').strip().lower() in ('1', 'true', 'yes'):
        config['notifications']={'enabled':False}
    if args.action=='note':
        if not args.channel or not args.date or not args.message:p.error('note requires --channel, --date and --message')
        ledger=Ledger(PROJECT/config['root'])
        try:
            with ledger.db:ledger.db.execute('INSERT INTO operator_events(created_at,target_date,channel,note) VALUES(?,?,?,?)',
                (stamp(),args.date.isoformat(),args.channel,args.message))
            ledger.summarize(config)
        finally:ledger.close()
        return 0
    if args.action=='report':
        ledger=Ledger(PROJECT/config['root'])
        try:print(json.dumps(ledger.summarize(config),ensure_ascii=False,indent=2))
        finally:ledger.close()
        return 0
    if not args.channel:p.error('--channel required for run')
    calendar=TradingCalendar(PROJECT/config['calendar'])
    now=datetime.now(CST)
    target=args.date or (now.date() if now.time()>=time(16,30) else calendar.latest_completed(now))
    if args.dry_run:
        print(json.dumps(plan(config,args.channel,target,args.baseline,full_backfill=args.full_backfill),ensure_ascii=False,indent=2));return 0
    if target==datetime.now(CST).date() and datetime.now(CST).time()<time(16,30):
        raise ValueError('Refusing to download an unfinished trading day before 16:30 CST')
    return run_channel(config,args.channel,target,args.baseline,full_backfill=args.full_backfill)

if __name__=='__main__':
    try:raise SystemExit(main())
    except (ValueError,RuntimeError,OSError) as exc:print(str(exc),file=sys.stderr);raise SystemExit(1)
