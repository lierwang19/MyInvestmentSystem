#!/usr/bin/env python3
"""Container tasks: separate input collection from network-free calculation."""
from contextlib import closing
import csv
from datetime import date
import json
import math
from pathlib import Path
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(os.environ.get('MIS_PROJECT_ROOT') or Path(__file__).resolve().parents[1])
_CODE_ROOT = Path(__file__).resolve().parents[1]
if str(_CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CODE_ROOT))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from web.backend.services import data_maintenance as maintenance
from web.backend.services.data_center import write_json


_ACTIVE_RUN_MARKER: Path | None = None
_ACTIVE_RUN_ID: str | None = None
_ACTIVE_RUN_LOCK = threading.Lock()
_UNREAPED_CHILDREN = False


def _register_child_pgid(pgid: int, *, add: bool) -> bool:
    try:
        import fcntl as _fcntl
    except ImportError:
        from web.backend import file_lock as _fcntl
    if _ACTIVE_RUN_MARKER is None:
        return True
    if pgid <= 1:
        return False
    lock_path = _ACTIVE_RUN_MARKER.with_suffix('.lock')
    with _ACTIVE_RUN_LOCK:
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            with lock_path.open('a+', encoding='utf-8') as lf:
                _fcntl.flock(lf.fileno(), _fcntl.LOCK_EX)
                try:
                    info = json.loads(_ACTIVE_RUN_MARKER.read_text(encoding='utf-8')) if _ACTIVE_RUN_MARKER.is_file() else {}
                    if not isinstance(info, dict):
                        return False
                    if add and info.get('killing'):
                        return False
                    raw_children = info.get('child_pgids') or []
                    if not isinstance(raw_children, list):
                        return False
                    children = []
                    for x in raw_children:
                        if isinstance(x, bool) or not isinstance(x, int) or x <= 1:
                            return False
                        children.append(x)
                    if add:
                        if pgid not in children:
                            children.append(pgid)
                    else:
                        children = [x for x in children if x != pgid]
                    info['child_pgids'] = children
                    write_json(_ACTIVE_RUN_MARKER, info)
                    return True
                finally:
                    _fcntl.flock(lf.fileno(), _fcntl.LOCK_UN)
        except Exception:
            return False


def _self_pgid() -> int:
    return os.getpid() if sys.platform == 'win32' else os.getpgid(0)


def _win_no_window_kwargs() -> dict:
    if sys.platform == 'win32':
        return {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)}
    return {}


def _win_pid_is_alive(pid: int) -> bool:
    """Check whether a Windows PID is still active without triggering WinError 87 via os.kill(pid, 0)."""
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    ERROR_ACCESS_DENIED = 5

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        err = ctypes.get_last_error()
        # Access denied means the process exists under another privilege context; treat as alive.
        return err == ERROR_ACCESS_DENIED
    try:
        exit_code = wintypes.DWORD(0)
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return exit_code.value == STILL_ACTIVE
        return True
    finally:
        kernel32.CloseHandle(handle)


def _signal_pgid(pgid: int, sig: int) -> None:
    if sys.platform == 'win32':
        if sig == 0:
            if not _win_pid_is_alive(pgid):
                raise ProcessLookupError(pgid)
        else:
            subprocess.run(
                ['taskkill', '/PID', str(pgid), '/T', '/F'],
                capture_output=True,
                check=False,
                timeout=10,
                **_win_no_window_kwargs(),
            )
    else:
        os.killpg(pgid, sig)


def _terminate_pgid_and_confirm(pgid: int, term_wait: float = 3.0, kill_wait: float = 2.0) -> bool:
    if pgid <= 1 or pgid == _self_pgid():
        return True
    sigs = ((signal.SIGTERM, term_wait),) if sys.platform == 'win32' else ((signal.SIGTERM, term_wait), (signal.SIGKILL, kill_wait))
    for sig, wait_s in sigs:
        try:
            _signal_pgid(pgid, sig)
        except ProcessLookupError:
            return True
        except OSError:
            break
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            try:
                _signal_pgid(pgid, 0)
            except ProcessLookupError:
                return True
            except OSError:
                break
            time.sleep(0.1)
    try:
        _signal_pgid(pgid, 0)
        return False
    except ProcessLookupError:
        return True
    except OSError:
        return False


def _record_unreaped_pgid(pgid: int) -> None:
    try:
        blocker = ROOT / 'data/data_center/cleanup-blocked.json'
        info = json.loads(blocker.read_text(encoding='utf-8')) if blocker.is_file() else {}
        if not isinstance(info, dict):
            info = {}
        pgids = [x for x in (info.get('unreaped_pgids') or []) if isinstance(x, int) and not isinstance(x, bool) and x > 1]
        if pgid > 1 and pgid not in pgids:
            pgids.append(pgid)
        info.update({'run_id': _ACTIVE_RUN_ID or info.get('run_id') or 'unknown', 'unreaped': True, 'unreaped_pgids': pgids, 'blocked_at': time.time()})
        write_json(blocker, info)
    except OSError:
        pass


def _run_subproc_pg(cmd, *, cwd, env=None, timeout=1200):
    """Run a child command inside the tracked main task process group so main PGID kill atomically covers all descendants."""
    global _UNREAPED_CHILDREN
    # 不再单独 start_new_session：子进程天然与主任务共享同一 PGID（由 _arm_run_tracking 的 os.setsid 建立），
    # 彻底消除 Popen 与 child_pgids 登记之间的竞态窗口。
    def _kill_win_tree(p: subprocess.Popen) -> bool:
        try:
            res = subprocess.run(
                ['taskkill', '/PID', str(p.pid), '/T', '/F'],
                capture_output=True,
                check=False,
                timeout=10,
                **_win_no_window_kwargs(),
            )
            p.wait(timeout=3.0)
            return res.returncode in (0, 128) and p.poll() is not None
        except Exception:
            return False

    proc = subprocess.Popen(cmd, cwd=cwd, env=env, **_win_no_window_kwargs())
    registered_win_child = False
    tree_clean = True
    if sys.platform == 'win32' and _ACTIVE_RUN_MARKER is not None:
        registered_win_child = _register_child_pgid(proc.pid, add=True)
        if not registered_win_child:
            if not _kill_win_tree(proc):
                _UNREAPED_CHILDREN = True
                _record_unreaped_pgid(proc.pid)
            raise RuntimeError('RUN_CANCELLED_OR_REGISTER_FAILED: 无法登记 Windows 子进程，已中止')
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        if sys.platform == 'win32':
            tree_clean = _kill_win_tree(proc)
            if not tree_clean:
                _UNREAPED_CHILDREN = True
                _record_unreaped_pgid(proc.pid)
                raise RuntimeError('UNREAPED_SUBPROCESS: Windows 子进程树超时且未能确认退出，已中止后续采集与合并')
        else:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    _UNREAPED_CHILDREN = True
                    _record_unreaped_pgid(_self_pgid())
                    raise RuntimeError('UNREAPED_SUBPROCESS: 子进程超时且未能确认退出，已中止后续采集与合并')
        raise
    finally:
        if registered_win_child and tree_clean and proc.poll() is not None:
            _register_child_pgid(proc.pid, add=False)
    if rc != 0:
        raise subprocess.CalledProcessError(rc, cmd)


def _terminate_pre_arm_run_id(run_id: str) -> bool:
    """Find and terminate any container process launched with --run-id <run_id> even before _arm_run_tracking() wrote pgid."""
    if sys.platform == 'win32':
        return True
    my_pid = os.getpid()
    my_pgid = _self_pgid()
    token = f'--run-id\x00{run_id}\x00'.encode('utf-8')
    kill_token = b'--kill-run-id\x00'

    def _find_matching_pids() -> list[int]:
        found = []
        proc_root = Path('/proc')
        if not proc_root.is_dir():
            return found
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == my_pid:
                continue
            try:
                raw = (entry / 'cmdline').read_bytes()
            except OSError:
                continue
            if token in raw and kill_token not in raw:
                found.append(pid)
        return found

    pids = _find_matching_pids()
    if not pids:
        return True
    for sig, wait_s in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 2.0)):
        for pid in list(pids):
            try:
                pg = os.getpgid(pid)
                if pg > 1 and pg != my_pgid:
                    os.killpg(pg, sig)
                else:
                    os.kill(pid, sig)
            except ProcessLookupError:
                pass
            except OSError:
                pass
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            pids = _find_matching_pids()
            if not pids:
                return True
            time.sleep(0.1)
    return not _find_matching_pids()


def _kill_tracked_run(root: Path, run_id: str) -> dict:
    """Coordinate kill with registration lock: mark killing=True, kill main PGID (or pre-arm PIDs) first, then reap all child PGIDs."""
    try:
        import fcntl as _fcntl
    except ImportError:
        from web.backend import file_lock as _fcntl
    import re as _re
    if not run_id or not _re.fullmatch(r'[A-Za-z0-9_-]{6,64}', run_id):
        raise ValueError(f'Invalid run_id: {run_id}')
    marker = Path(root) / 'data/data_center/running' / f'{run_id}.json'
    if not marker.is_file():
        pre_exited = _terminate_pre_arm_run_id(run_id)
        return {'run_id': run_id, 'status': 'not_running' if pre_exited else 'pre_arm_alive', 'exited': pre_exited}
    lock_path = marker.with_suffix('.lock')

    def _read_and_validate(*, mark_killing: bool = False):
        with lock_path.open('a+', encoding='utf-8') as lf:
            _fcntl.flock(lf.fileno(), _fcntl.LOCK_EX)
            try:
                info = json.loads(marker.read_text(encoding='utf-8'))
                if not isinstance(info, dict):
                    return None
                state = str(info.get('state') or '')
                raw_pgid = info.get('pgid') if 'pgid' in info else info.get('pid')
                if raw_pgid is None and state in ('starting', 'cancelled'):
                    if mark_killing and not info.get('killing'):
                        info['killing'] = True
                        info['state'] = 'cancelled'
                        write_json(marker, info)
                    return None, []
                if isinstance(raw_pgid, bool) or not isinstance(raw_pgid, int) or raw_pgid <= 1:
                    return None
                raw_children = info.get('child_pgids', [])
                if not isinstance(raw_children, list):
                    return None
                children = []
                for x in raw_children:
                    if isinstance(x, bool) or not isinstance(x, int) or x <= 1:
                        return None
                    children.append(x)
                if mark_killing and not info.get('killing'):
                    info['killing'] = True
                    write_json(marker, info)
                return raw_pgid, children
            except Exception:
                return None
            finally:
                _fcntl.flock(lf.fileno(), _fcntl.LOCK_UN)

    parsed = _read_and_validate(mark_killing=True)
    if parsed is None:
        return {'run_id': run_id, 'status': 'corrupt_marker', 'exited': False}
    pgid, child_pgids = parsed

    if pgid is None:
        # 登记前中断：已置 killing=True 阻止延迟启动，同时扫描 /proc 清理已进入容器但尚未写 pgid 的进程
        exited = _terminate_pre_arm_run_id(run_id)
        parsed2 = _read_and_validate(mark_killing=False)
        if isinstance(parsed2, tuple) and parsed2[0] is not None:
            pgid, child_pgids2 = parsed2
            if not _terminate_pgid_and_confirm(pgid, term_wait=3.0, kill_wait=2.0):
                exited = False
            all_children = list(dict.fromkeys([*child_pgids, *child_pgids2]))
            for g in all_children:
                if not _terminate_pgid_and_confirm(g, term_wait=3.0, kill_wait=2.0):
                    exited = False
        else:
            all_children = []
    else:
        # 先终止主进程组（阻止再派生新子任务），再重新读取 child_pgids 终止所有子组
        exited = _terminate_pgid_and_confirm(pgid, term_wait=3.0, kill_wait=2.0)
        parsed2 = _read_and_validate(mark_killing=False)
        if parsed2 is None:
            return {'run_id': run_id, 'status': 'corrupt_marker', 'exited': False}
        _, child_pgids2 = parsed2
        all_children = list(dict.fromkeys([*child_pgids, *child_pgids2]))
        for g in all_children:
            if not _terminate_pgid_and_confirm(g, term_wait=3.0, kill_wait=2.0):
                exited = False

    # 同时检查 cleanup-blocked.json 中是否记录了该 run_id 的未登记子组
    blocker = Path(root) / 'data/data_center/cleanup-blocked.json'
    if blocker.is_file():
        try:
            binfo = json.loads(blocker.read_text(encoding='utf-8'))
            if isinstance(binfo, dict) and binfo.get('run_id') == run_id:
                for g in (binfo.get('unreaped_pgids') or []):
                    if isinstance(g, int) and not isinstance(g, bool) and g > 1:
                        if not _terminate_pgid_and_confirm(g, term_wait=2.0, kill_wait=2.0):
                            exited = False
        except Exception:
            exited = False

    if exited:
        try:
            marker.unlink(missing_ok=True)
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
    return {'run_id': run_id, 'pgid': pgid, 'child_pgids': all_children, 'exited': exited}


def _arm_run_tracking(root: Path, run_id: str | None, timeout_sec: int | None):
    """Register container task PGID and optional internal deadline watchdog."""
    global _ACTIVE_RUN_MARKER, _ACTIVE_RUN_ID, _UNREAPED_CHILDREN
    try:
        import fcntl as _fcntl
    except ImportError:
        from web.backend import file_lock as _fcntl
    import re as _re
    _UNREAPED_CHILDREN = False
    marker = None
    timer = None
    if run_id:
        if not _re.fullmatch(r'[A-Za-z0-9_-]{6,64}', run_id):
            raise ValueError(f'Invalid run_id: {run_id}')
        if sys.platform != 'win32':
            try:
                os.setsid()
            except OSError:
                pass
            pgid = os.getpgid(0)
        else:
            pgid = os.getpid()
        marker = Path(root) / 'data/data_center/running' / f'{run_id}.json'
        marker.parent.mkdir(parents=True, exist_ok=True)
        lock_path = marker.with_suffix('.lock')
        with lock_path.open('a+', encoding='utf-8') as lf:
            _fcntl.flock(lf.fileno(), _fcntl.LOCK_EX)
            try:
                if not marker.is_file():
                    raise RuntimeError(f'RUN_CANCELLED_BEFORE_START: {run_id}')
                try:
                    prev = json.loads(marker.read_text(encoding='utf-8'))
                except Exception:
                    raise RuntimeError(f'RUN_CANCELLED_BEFORE_START: {run_id}')
                if (not isinstance(prev, dict)
                        or prev.get('killing')
                        or prev.get('state') != 'starting'):
                    raise RuntimeError(f'RUN_CANCELLED_BEFORE_START: {run_id}')
                write_json(marker, {
                    'run_id': run_id,
                    'state': 'running',
                    'pid': os.getpid(),
                    'pgid': pgid,
                    'child_pgids': [],
                    'killing': False,
                    'started_at': time.time(),
                })
            finally:
                _fcntl.flock(lf.fileno(), _fcntl.LOCK_UN)
        _ACTIVE_RUN_MARKER = marker
        _ACTIVE_RUN_ID = run_id
        if timeout_sec and timeout_sec > 0:
            def _on_deadline():
                try:
                    _signal_pgid(pgid, signal.SIGTERM)
                except OSError:
                    pass
                if sys.platform != 'win32':
                    time.sleep(2.0)
                    try:
                        _signal_pgid(pgid, signal.SIGKILL)
                    except OSError:
                        pass
            timer = threading.Timer(float(timeout_sec), _on_deadline)
            timer.daemon = True
            timer.start()
    return marker, timer


def calculate_valuation(root,opts):
    from web.backend.services.canonical_valuation import calculate
    return calculate(root,opts)


def merge_inputs(root,staged,opts,*,force=False):
    """Publish bounded validated inputs; ordinary repair never overwrites conflicts."""
    import uuid
    conflicts=[];prices=0;financials=0
    with closing(maintenance.read_db(staged)) as source, closing(sqlite3.connect(Path(root)/'data/market.db',timeout=120)) as target, target:
        target.execute('BEGIN IMMEDIATE')
        tables={r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'daily_price' in tables:
            for r in source.execute('SELECT ts_code,trade_date,open,high,low,close,volume,amount FROM daily_price WHERE trade_date BETWEEN ? AND ?',(opts['start'],opts['end'])):
                if any(not isinstance(r[k],(int,float)) or not math.isfinite(r[k]) for k in range(2,8)) or not 0<r[4]<=min(r[2],r[5])<=max(r[2],r[5])<=r[3] or r[6]<0 or r[7]<0:
                    conflicts.append(dict(ts_code=r[0],date=r[1],reason='行情数值或单位校验失败'));continue
                old=target.execute('SELECT open,high,low,close,volume,amount FROM daily_price WHERE ts_code=? AND trade_date=?',tuple(r[:2])).fetchone()
                if old and not force:
                    if any(a is not None and not math.isclose(a,b,rel_tol=1e-6,abs_tol=1e-8) for a,b in zip(old,tuple(r[2:]))):
                        conflicts.append(dict(ts_code=r[0],date=r[1],reason='已有行情与备用来源不同，保留原值'));continue
                    if all(value is not None for value in old):continue
                target.execute('''INSERT INTO daily_price(ts_code,trade_date,open,high,low,close,volume,amount) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(ts_code,trade_date) DO UPDATE SET open=excluded.open,high=excluded.high,low=excluded.low,close=excluded.close,volume=excluded.volume,amount=excluded.amount''',tuple(r));prices+=1
        if 'fin_indicators_q' in tables:
            for r in source.execute('SELECT ts_code,period_end,announce_date,bvps,eps_ttm,source FROM fin_indicators_q'):
                if (r[2] and r[2]>opts['end']) or r[1]>opts['end'] or any(v is not None and (not isinstance(v,(int,float)) or not math.isfinite(v)) for v in (r[3],r[4])):
                    conflicts.append(dict(ts_code=r[0],period=r[1],reason='财务输入超出截止日期或数值无效'));continue
                old=target.execute('SELECT announce_date,bvps,eps_ttm FROM fin_indicators_q WHERE ts_code=? AND period_end=?',tuple(r[:2])).fetchone()
                values=list(r)
                if old and not force:
                    mismatch=any(a is not None and b is not None and (a!=b if isinstance(a,str) else not math.isclose(a,b,rel_tol=1e-6,abs_tol=1e-8)) for a,b in zip(old,tuple(r[2:5])))
                    if mismatch:
                        conflicts.append(dict(ts_code=r[0],period=r[1],reason='财务来源数值冲突，保留原记录'));continue
                    for index,previous in zip((2,3,4),old):
                        if previous is not None:values[index]=previous
                target.execute('''INSERT INTO fin_indicators_q(ts_code,period_end,announce_date,bvps,eps_ttm,source) VALUES(?,?,?,?,?,?) ON CONFLICT(ts_code,period_end) DO UPDATE SET announce_date=excluded.announce_date,bvps=excluded.bvps,eps_ttm=excluded.eps_ttm,source=excluded.source''',values);financials+=1
    artifact=None
    if conflicts:
        artifact='data/data_center/conflicts/'+uuid.uuid4().hex+'.json'
        write_json(Path(root)/artifact,conflicts)
    return dict(price_rows=prices,financial_rows=financials,conflict_count=len(conflicts),conflict_samples=conflicts[:20],conflict_report=artifact)


def collect_inputs(root,opts,*,force=False):
    diagnosis=maintenance.diagnose(root,opts['end'],opts['scope'])
    groups={i['key']:i['codes'] for i in diagnosis['items']}
    with closing(maintenance.read_db(Path(root)/'data/market.db')) as source:
        stocks=maintenance.targets(root,opts['scope'],source,opts['end'])
    price=stocks if force else groups['price']
    financial=stocks if force else sorted(set(groups['financial']+groups['financial_stale']+groups['financial_fields']))
    base={}
    with (Path(root)/'stock_industry_base.csv').open(encoding='utf-8-sig', newline='') as stream:
        base={row['ts_code']:row for row in csv.DictReader(stream)}
    unsupported=sorted(s for s in set(price)|set(financial) if s not in base or s.endswith('.BJ'))
    price=[s for s in price if s not in unsupported];financial=[s for s in financial if s not in unsupported]
    from web.backend.api.settings import get_setting_value
    import os
    env=os.environ.copy()
    token=get_setting_value('tushare_token','')
    if token:env['TUSHARE_TOKEN']=token
    source=opts['source']
    if source not in ('tushare','akshare'):
        source=get_setting_value('etl_source','akshare')
        if source not in ('tushare','akshare'):source='akshare'
    if source=='tushare' and not token:raise ValueError('Tushare 未配置 Token，未执行备用抓取')
    with tempfile.TemporaryDirectory(prefix='data-input-',dir=Path(root)/'data') as name:
        work=Path(name);staged=work/'inputs.sqlite'
        sqlite3.connect(staged).close()
        errors=[]
        def base_file(codes,label):
            path=work/(label+'.csv')
            with path.open('w',newline='',encoding='utf-8-sig') as stream:
                writer=csv.DictWriter(stream,fieldnames=['ts_code','name','tdx_l1']);writer.writeheader()
                writer.writerows({k:base[s].get(k,'') for k in writer.fieldnames} for s in codes)
            return path
        if price:
            # Existing consumers require adjusted inputs; these never overwrite
            # accepted raw prices in market_raw_daily.
            order='ts' if source=='tushare' else 'tx,sina,em'
            _script = (Path(root)/'scripts/etl/get_market_data_db_robust.py')
            if not _script.is_file(): _script = _CODE_ROOT/'scripts/etl/get_market_data_db_robust.py'
            cmd=[sys.executable,str(_script),'--base',str(base_file(price,'price')),'--db',str(staged),'--out',str(work/'price.csv'),'--skip-spot','1','--order',order,'--adjust','qfq','--end-target','date','--end-date',opts['end'],'--start-date',opts['start'],'--lookback-init',str(max(10,(date.fromisoformat(opts['end'])-date.fromisoformat(opts['start'])).days+1)),'--log-dir',str(work/'logs')]
            try:_run_subproc_pg(cmd,cwd=root,env=env,timeout=1200)
            except subprocess.CalledProcessError:errors.append('行情输入采集未完整完成，详见任务日志')
        if financial:
            _fin_script = (Path(root)/'scripts/etl/build_fundamentals_and_valuation.py')
            if not _fin_script.is_file(): _fin_script = _CODE_ROOT/'scripts/etl/build_fundamentals_and_valuation.py'
            cmd=[sys.executable,str(_fin_script),'--base-file',str(base_file(financial,'financial')),'--db',str(staged),'--source',source,'--force-refresh','--fetch-only','--log-dir',str(work/'financial-logs')]
            try:_run_subproc_pg(cmd,cwd=root,env=env,timeout=1200)
            except subprocess.CalledProcessError:errors.append('财务输入采集未完整完成，详见任务日志')
        merged=merge_inputs(root,staged,opts,force=force)
    after=maintenance.diagnose(root,opts['end'],opts['scope'])
    return dict(price_targets=len(price),financial_targets=len(financial),unsupported=unsupported,remaining={i['key']:i['count'] for i in after['items']},calculation_performed=False,source=source,fetch_errors=errors,**merged)


def execute(root,job):
    opts=job['options']
    if job['kind']=='validation':
        from operations.valuation_support import collect
        quotes=collect(root,opts['end'],opts['scope'])
        from operations.valuation_evidence import collect as collect_evidence
        return dict(quotes=quotes,evidence=collect_evidence(root,opts['end'],opts['scope']))
    if job['kind']=='recalculate':
        if opts['target']=='valuation':return calculate_valuation(root,opts)
        if maintenance.diagnose(root,opts['end'],opts['scope'])['risk_missing']:
            raise ValueError('风险数据缺失，评分暂停，原股票池保留')
        sys.path.insert(0,str(_CODE_ROOT/'scripts/scoring'))
        import scoring
        with tempfile.TemporaryDirectory(prefix='score-input-',dir=Path(root)/'data') as folder:
            enriched=Path(folder)/'market.csv'
            _enr_script = (Path(root)/'scripts/etl/make_market_enriched_from_db.py')
            if not _enr_script.is_file(): _enr_script = _CODE_ROOT/'scripts/etl/make_market_enriched_from_db.py'
            _run_subproc_pg([sys.executable,str(_enr_script),'--base',str(Path(root)/'stock_industry_base.csv'),'--db',str(Path(root)/'data/market.db'),'--out',str(enriched),'--use-tushare','0'],cwd=root,timeout=600)
            with enriched.open(encoding='utf-8-sig') as stream:
                dates={r.get('snapshot_trade_date','') for r in csv.DictReader(stream)}
            if not dates or min(dates)<opts['end']:raise ValueError('评分行情输入落后于目标日，原股票池保留；请先补齐输入')
            return scoring.run_scoring(config_path=str(Path(root)/'config/scoring.yaml'),base_path=str(Path(root)/'stock_industry_base.csv'),enriched_path=str(enriched),user_db_path=str(Path(root)/'data/user_data.db'),write_csv=False)

    return collect_inputs(root,opts,force=job['kind']=='regrab')


def main(argv=None):
    global _ACTIVE_RUN_MARKER
    import argparse,re
    parser=argparse.ArgumentParser()
    parser.add_argument('--job-id')
    parser.add_argument('--auto-valuation')
    parser.add_argument('--auto-market-pb')
    parser.add_argument('--post-publish-catchup')
    parser.add_argument('--sync-industry',action='store_true')
    parser.add_argument('--run-id')
    parser.add_argument('--timeout',type=int,default=None)
    parser.add_argument('--kill-run-id')
    args=parser.parse_args(argv)
    if args.kill_run_id:
        res=_kill_tracked_run(ROOT,args.kill_run_id)
        print(json.dumps(res,ensure_ascii=False))
        return 0 if res.get('exited') else 1
    marker,timer=_arm_run_tracking(ROOT,args.run_id,args.timeout)
    try:
        if args.sync_industry:
            from web.backend.api.system import execute_industry_sync
            result=execute_industry_sync(ROOT)
            print(json.dumps(result,ensure_ascii=False))
            if result.get('status')!='success':return 1
        elif args.auto_market_pb:
            from scripts.etl.market_aggregate import calculate,enrich_missing_metadata
            day=date.fromisoformat(args.auto_market_pb).isoformat()
            try:
                print(json.dumps(enrich_missing_metadata(ROOT,day),ensure_ascii=False))
            except Exception as exc:
                # Metadata repair is best-effort; a network outage must not stop the PB job.
                print(f'元数据自动核验失败，继续使用已存数据计算：{exc}',file=sys.stderr)
            result=calculate(ROOT,day)
            print(json.dumps(result,ensure_ascii=False))
            if result['status']=='blocked':return 2
        elif args.post_publish_catchup:
            day=date.fromisoformat(args.post_publish_catchup).isoformat()
            from web.backend.scheduler import run_post_publish_catchup
            run_post_publish_catchup(day)
        elif args.auto_valuation:
            day=date.fromisoformat(args.auto_valuation).isoformat()
            from operations.valuation_support import collect
            from web.backend.services.canonical_valuation import calculate
            print(json.dumps(collect(ROOT,day,collect_quotes=False),ensure_ascii=False))
            opts=dict(scope='universe',start=day,end=day)
            print(json.dumps(calculate(ROOT,opts),ensure_ascii=False))
            try:
                from web.backend.scheduler import run_canonical_risk_scan
                risk_result=run_canonical_risk_scan(
                    root=ROOT,
                    user_db_path=str(ROOT/'data/user_data.db'),
                    market_db_path=str(ROOT/'data/market.db'),
                )
                print(json.dumps({'risk_scan':risk_result},ensure_ascii=False))
            except Exception as exc:
                print(f'自动全市场风险扫描失败（不影响估值发布）：{exc}',file=sys.stderr)
        else:
            if not args.job_id or not re.fullmatch(r'[0-9]{8}T[0-9]{6}-[a-f0-9]{12}',args.job_id):raise ValueError('Invalid job ID')
            job=json.loads((ROOT/'data/data_center/jobs'/(args.job_id+'.json')).read_text(encoding='utf-8'))
            result=execute(ROOT,job)
            write_json(ROOT/'data/data_center/results'/(args.job_id+'.json'),result)
        return 0
    finally:
        _ACTIVE_RUN_MARKER = None
        if timer is not None:
            timer.cancel()
        if marker is not None and _UNREAPED_CHILDREN:
            # 保留 marker 由 worker 统一消费（核实整个进程组退出后再删除），
            # 并在存在已知未回收子进程时合并更新 cleanup-blocked.json。
            try:
                info = json.loads(marker.read_text(encoding='utf-8')) if marker.is_file() else {}
                info['unreaped'] = True
                write_json(marker, info)
                _record_unreaped_pgid(os.getpid() if sys.platform == 'win32' else os.getpgid(0))
            except OSError:
                pass


if __name__=='__main__':
    raise SystemExit(main())
