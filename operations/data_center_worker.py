#!/usr/bin/env python3
"""Host worker: durable UI jobs and accepted-channel publication, no business reads from staging."""
from contextlib import closing
from datetime import date, datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import traceback
import uuid
from zoneinfo import ZoneInfo

ROOT = Path(os.environ.get('MIS_PROJECT_ROOT') or Path(__file__).resolve().parents[1]).resolve()
_CODE_ROOT = Path(__file__).resolve().parents[1].resolve()
if str(_CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CODE_ROOT))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
try:
    import fcntl
except ImportError:
    from web.backend import file_lock as fcntl
from web.backend.services.data_center import write_json, jobs
from scripts.etl.market_store import publish, now
from scripts.etl.windows_industry_pull import (
    compute_industry_market_alignment,
    pull_from_windows,
    read_optional_json,
)


def _in_container_mode() -> bool:
    return (
        os.environ.get('DATA_CENTER_IN_CONTAINER', '').strip().lower() in ('1', 'true', 'yes', 'on')
        or os.environ.get('MIS_DESKTOP_MODE', '').strip().lower() in ('1', 'true', 'yes', 'on')
    )


def _compute_cmd_prefix() -> list[str]:
    if _in_container_mode():
        if getattr(sys, 'frozen', False):
            return [sys.executable, '--mis-compute']
        return [sys.executable, str(_CODE_ROOT / 'operations/data_center_compute.py')]
    return ['docker', 'exec', 'invest_backend', 'python', 'operations/data_center_compute.py']


def latest_session():
    tools_dir = str(_CODE_ROOT/'scripts/tools')
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    from tdx_observation import TradingCalendar
    clock=datetime.now(ZoneInfo('Asia/Shanghai'))
    from datetime import timedelta
    day=clock.date() if clock.hour*60+clock.minute>=16*60+30 else clock.date()-timedelta(days=1)
    return TradingCalendar(ROOT/'config/tdx_trading_calendar.json').latest_completed(clock).isoformat()


def backup():
    import hashlib
    import os
    import shutil
    from operations import backup_store
    stamp = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%dT%H%M%S')
    with backup_store.backup_root_lock(backup_store.BACKUP_ROOT):
        backup_store.ensure_space(backup_store.BACKUP_ROOT)
        folder = backup_store.allocate_backup_dir(backup_store.BACKUP_ROOT, 'data-center', stamp)
        pub_seq = backup_store.get_publish_seq(backup_store.BACKUP_ROOT, folder.name)
        staging = backup_store.BACKUP_ROOT / f'.staging-{folder.name}-{os.getpid()}'
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=False)
        staging.chmod(0o700)
        try:
            items = []
            for name in ('market.db', 'user_data.db'):
                source = sqlite3.connect((ROOT / 'data' / name).resolve().as_uri() + '?mode=ro', uri=True)
                target = sqlite3.connect(staging / name)
                try:
                    source.backup(target)
                    check = target.execute('PRAGMA quick_check').fetchone()[0]
                    if check != 'ok':
                        raise ValueError('Backup integrity check failed: ' + name)
                finally:
                    target.close()
                    source.close()
                backup_store._fsync_file_path(staging / name)
                digest = hashlib.sha256()
                with (staging / name).open('rb') as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b''):
                        digest.update(block)
                items.append(dict(name=name, sha256=digest.hexdigest(), quick_check=check))
            write_json(staging / 'manifest.json', dict(status='complete', created_at=now(), publish_seq=pub_seq, databases=items))
            backup_store._fsync_tree_bottom_up(staging)
            staging.rename(folder)
            backup_store._fsync_dir_path(backup_store.BACKUP_ROOT)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        if sys.platform != 'linux':
            # Windows/macOS lack Linux inotify and POSIX directory readonly semantics;
            # keep retention pruning while skipping Linux-only fchmod/inotify sealing.
            backup_store.prune(backup_store.BACKUP_ROOT, protect={folder}, require_protected_complete=True)
            fp_portable = _backup_dir_fingerprint(folder, require_readonly=False)
            return dict(directory=str(folder), databases=items, verified_fingerprint=fp_portable)
        with backup_store.staged_eviction_scope(backup_store.BACKUP_ROOT) as evict_tx:
            backup_store.prune(backup_store.BACKUP_ROOT, protect={folder}, require_protected_complete=True)
            max_ctime_ns = backup_store._seal_tree_readonly(folder)
            backup_store._wait_for_fs_ctime_tick(backup_store.BACKUP_ROOT, max_ctime_ns)
            with backup_store._TreeMutationWatcher(folder) as watcher:
                fp_pre = _backup_dir_fingerprint(folder, require_readonly=True)
                st_post = backup_store._inspect_backup_state(folder, verify_hash=True)
                fp_post = _backup_dir_fingerprint(folder, require_readonly=True)
                fp_confirm = _backup_dir_fingerprint(folder, require_readonly=True, reverse=True)
                if (
                    st_post != 'complete'
                    or fp_pre is None
                    or fp_post is None
                    or fp_confirm is None
                    or fp_post != fp_pre
                    or fp_confirm != fp_pre
                    or watcher.has_events()
                ):
                    raise RuntimeError(f'Published backup failed post-prune integrity verification ({st_post}): {folder}')
                evict_tx.commit(pre_commit_check=watcher.assert_clean, suppress_post_commit_errors=True)
        return dict(directory=str(folder), databases=items, verified_fingerprint=fp_post)


def _backup_dir_fingerprint(backup_dir: Path, *, require_readonly: bool = False, reverse: bool = False):
    """提取备份目录三文件只读 lstat() 指纹（含权限位），防止每 30 秒全量哈希 12GB 数据库。"""
    import stat as stat_mod

    try:
        dir_st = backup_dir.lstat()
    except OSError:
        return None
    if stat_mod.S_ISLNK(dir_st.st_mode) or not stat_mod.S_ISDIR(dir_st.st_mode):
        return None
    if require_readonly and (stat_mod.S_IMODE(dir_st.st_mode) & 0o222) != 0:
        return None
    fp = {'.': [dir_st.st_dev, dir_st.st_ino, dir_st.st_mode, dir_st.st_mtime_ns, dir_st.st_ctime_ns]}
    names = ('manifest.json', 'market.db', 'user_data.db')
    if reverse:
        names = tuple(reversed(names))
    for fname in names:
        fpath = backup_dir / fname
        try:
            st = fpath.lstat()
        except OSError:
            return None
        if stat_mod.S_ISLNK(st.st_mode) or not stat_mod.S_ISREG(st.st_mode):
            return None
        if require_readonly and (stat_mod.S_IMODE(st.st_mode) & 0o222) != 0:
            return None
        fp[fname] = [st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
    try:
        dir_st2 = backup_dir.lstat()
    except OSError:
        return None
    if stat_mod.S_ISLNK(dir_st2.st_mode) or not stat_mod.S_ISDIR(dir_st2.st_mode):
        return None
    if [dir_st2.st_dev, dir_st2.st_ino, dir_st2.st_mode, dir_st2.st_mtime_ns, dir_st2.st_ctime_ns] != fp['.']:
        return None
    return fp


def _recover_pending_backup_evictions():
    from operations import backup_store
    root_path = backup_store.BACKUP_ROOT
    if not root_path.is_dir():
        return
    try:
        has_evict = any(e.name.startswith('.evict-') for e in root_path.iterdir())
    except OSError:
        return
    if has_evict:
        with backup_store.backup_root_lock(root_path):
            active_tx = backup_store._get_active_eviction_tx(root_path)
            backup_store.recover_staged_evictions(
                root_path,
                active_evict_dir=active_tx.evict_dir if active_tx is not None else None,
            )


def ensure_backup(day):
    from operations import backup_store
    if os.environ.get('DATA_CENTER_SKIP_AUTO_BACKUP', '').strip().lower() in ('1', 'true', 'yes', 'on'):
        return
    if _in_container_mode() and not backup_store.BACKUP_ROOT.exists():
        return
    _recover_pending_backup_evictions()
    marker = ROOT / 'data/data_center/prepublication-backup.json'
    previous = {}
    if marker.exists():
        try:
            loaded = json.loads(marker.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                previous = loaded
        except (OSError, ValueError, TypeError):
            previous = {}
    res_obj = previous.get('result')
    raw_dir = res_obj.get('directory') if isinstance(res_obj, dict) else None
    prev_dir = raw_dir.strip() if isinstance(raw_dir, str) else ''
    if previous.get('as_of') == day and prev_dir:
        prev_path = Path(prev_dir)
        cur_fp = _backup_dir_fingerprint(prev_path)
        prev_fp = previous.get('verified_fingerprint')
        if cur_fp is not None and isinstance(prev_fp, dict) and cur_fp == prev_fp:
            if backup_store.is_complete_backup(prev_path, verify_hash=False):
                return
        elif cur_fp is not None:
            with backup_store.backup_root_lock(backup_store.BACKUP_ROOT):
                fp_pre = _backup_dir_fingerprint(prev_path)
                if fp_pre is not None and backup_store._inspect_backup_state(prev_path, verify_hash=True) == 'complete':
                    fp_post = _backup_dir_fingerprint(prev_path)
                    if fp_post is not None and fp_post == fp_pre:
                        write_json(marker, dict(previous, verified_fingerprint=fp_post))
                        return
    with backup_store.backup_root_lock(backup_store.BACKUP_ROOT):
        result = backup()
        fp = result.pop('verified_fingerprint', None)
        target_dir = Path(result['directory'])
        if not isinstance(fp, dict):
            fp_pre = _backup_dir_fingerprint(target_dir)
            state = backup_store._inspect_backup_state(target_dir, verify_hash=True)
            fp_post = _backup_dir_fingerprint(target_dir)
            if state != 'complete' or fp_pre is None or fp_post is None or fp_post != fp_pre:
                raise RuntimeError(f'Published backup failed integrity verification ({state}): {target_dir}')
            fp = fp_post
        write_json(marker, dict(as_of=day, created_at=now(), result=result, verified_fingerprint=fp))


def _win_subprocess_kwargs(*, new_group: bool = False) -> dict:
    """Suppress console popups on Windows when worker spawns helper/compute/runtime processes."""
    if sys.platform != 'win32':
        return {}
    import subprocess
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    if new_group:
        flags |= getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    return {'creationflags': flags}


def _confirm_kill_container_run(run_id: str) -> bool:
    """Invoke --kill-run-id inside invest_backend and require explicit JSON {"exited": true} receipt."""
    import subprocess
    try:
        kill_proc = subprocess.run(
            [*_compute_cmd_prefix(), '--kill-run-id', run_id],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            check=False,
            timeout=20,
            **_win_subprocess_kwargs(),
        )
    except Exception:
        traceback.print_exc()
        return False
    if kill_proc.returncode != 0:
        return False
    lines = [ln.strip() for ln in (kill_proc.stdout or '').splitlines() if ln.strip()]
    if not lines:
        return False
    try:
        payload = json.loads(lines[-1])
        return bool(
            isinstance(payload, dict)
            and payload.get('run_id') == run_id
            and payload.get('exited') is True
        )
    except ValueError:
        return False


def _ensure_no_unreaped_container_run() -> None:
    """Block retries if a previous container task failed cleanup or left an orphan running marker."""
    blocker = ROOT / 'data/data_center/cleanup-blocked.json'
    if blocker.is_file():
        try:
            info = json.loads(blocker.read_text(encoding='utf-8'))
            prev_run_id = str(info.get('run_id') or '').strip()
        except Exception:
            prev_run_id = ''
        if prev_run_id and _confirm_kill_container_run(prev_run_id):
            try:
                blocker.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            raise RuntimeError(f'前序超时容器任务 {prev_run_id or "unknown"} 清理未确认退出，已阻断并发重试')

    # worker 崩溃/重启接管：核实并回收 data/data_center/running/*.json 中的全部遗留 marker
    running_dir = ROOT / 'data/data_center/running'
    if running_dir.is_dir():
        for m in sorted(running_dir.glob('*.json')):
            orphan_run_id = m.stem
            try:
                minfo = json.loads(m.read_text(encoding='utf-8'))
                if isinstance(minfo, dict) and str(minfo.get('run_id') or '').strip():
                    orphan_run_id = str(minfo['run_id']).strip()
            except Exception:
                pass
            if not _confirm_kill_container_run(orphan_run_id):
                _record_container_cleanup_blocked(orphan_run_id, ['orphan-marker-recovery'])
                raise RuntimeError(f'遗留容器任务 {orphan_run_id} 进程树清理未确认退出，已阻断本轮启动')


def _record_container_cleanup_blocked(run_id: str, compute_args) -> None:
    blocker = ROOT / 'data/data_center/cleanup-blocked.json'
    existing = {}
    if blocker.is_file():
        try:
            loaded = json.loads(blocker.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}
    existing.update({'run_id': run_id, 'compute_args': list(compute_args), 'blocked_at': now()})
    write_json(blocker, existing)


def _run_container_compute(compute_args, *, timeout, stdout_stream=None, capture_output=False, text=False, check=False):
    """Run data_center_compute.py inside invest_backend with explicit run_id timeout/kill confirmation."""
    import subprocess
    import time as _time

    _ensure_no_unreaped_container_run()
    run_id = uuid.uuid4().hex[:16]
    run_marker = ROOT / 'data/data_center/running' / f'{run_id}.json'
    run_marker.parent.mkdir(parents=True, exist_ok=True)
    # 在提交 docker exec 前持久化启动意图，杜绝“容器尚未写 pgid 时宿主中断”导致遗留任务漏回收
    lock_path = run_marker.with_suffix('.lock')
    with lock_path.open('a+', encoding='utf-8') as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            write_json(run_marker, {
                'run_id': run_id,
                'state': 'starting',
                'pid': None,
                'pgid': None,
                'child_pgids': [],
                'killing': False,
                'created_at': _time.time(),
                'compute_args': list(compute_args),
            })
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    cmd = [
        *_compute_cmd_prefix(),
        '--run-id', run_id, '--timeout', str(int(timeout)),
        *compute_args,
    ]
    kwargs = {'timeout': timeout, 'check': check, **_win_subprocess_kwargs()}
    if stdout_stream is not None:
        kwargs['stdout'] = stdout_stream
        kwargs['stderr'] = subprocess.STDOUT
    elif capture_output:
        kwargs['capture_output'] = True
        kwargs['text'] = text
        if text:
            kwargs['encoding'] = 'utf-8'
            kwargs['errors'] = 'replace'
    def _marker_unarmed_only() -> bool:
        if not run_marker.is_file():
            return False
        try:
            info = json.loads(run_marker.read_text(encoding='utf-8'))
            return isinstance(info, dict) and info.get('state') == 'starting' and info.get('pgid') is None
        except Exception:
            return False

    try:
        res = subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired:
        if not _confirm_kill_container_run(run_id):
            _record_container_cleanup_blocked(run_id, compute_args)
            raise RuntimeError(f'容器任务超时且进程树清理未确认退出（run_id={run_id}），已阻断后续重试')
        raise
    except Exception:
        if run_marker.is_file():
            if _marker_unarmed_only():
                run_marker.unlink(missing_ok=True)
                try:
                    lock_path.unlink(missing_ok=True)
                except PermissionError:
                    pass
            elif not _confirm_kill_container_run(run_id):
                _record_container_cleanup_blocked(run_id, compute_args)
                raise RuntimeError(f'容器任务异常且进程树清理未确认退出（run_id={run_id}），已阻断后续重试')
        raise
    if run_marker.is_file():
        if _marker_unarmed_only():
            run_marker.unlink(missing_ok=True)
            try:
                lock_path.unlink(missing_ok=True)
            except PermissionError:
                pass
        elif not _confirm_kill_container_run(run_id):
            _record_container_cleanup_blocked(run_id, compute_args)
            raise RuntimeError(f'容器任务退出但残留进程树未确认清空（run_id={run_id}），已阻断后续重试')
    return res


def _ensure_no_unreaped_runtime_run() -> None:
    """Block starting a new tdx_runtime job if a previous runtime process group failed exit confirmation."""
    import os as _os
    import signal as _sig
    import time as _time
    blocker = ROOT / 'data/data_center/runtime-cleanup-blocked.json'
    if not blocker.is_file():
        return
    if sys.platform == 'win32':
        try:
            info = json.loads(blocker.read_text(encoding='utf-8'))
            pgid = int(info.get('pgid') or 0)
        except Exception:
            raise RuntimeError('前序 tdx_runtime 阻断记录损坏，已阻止并发启动新采集任务')
        if pgid > 1:
            from operations.data_center_compute import _win_pid_is_alive
            if _win_pid_is_alive(pgid):
                raise RuntimeError(f'前序 tdx_runtime 进程（pid={pgid}）尚未退出，已阻断并发采集')
        blocker.unlink(missing_ok=True)
        return
    try:
        info = json.loads(blocker.read_text(encoding='utf-8'))
        pgid = int(info.get('pgid') or 0)
    except Exception:
        raise RuntimeError('前序 tdx_runtime 阻断记录损坏，已阻止并发启动新采集任务')
    if pgid > 1:
        for sig, wait_s in ((_sig.SIGTERM, 2.0), (_sig.SIGKILL, 2.0)):
            try:
                _os.killpg(pgid, sig)
            except ProcessLookupError:
                blocker.unlink(missing_ok=True)
                return
            except OSError:
                break
            deadline = _time.monotonic() + wait_s
            while _time.monotonic() < deadline:
                try:
                    _os.killpg(pgid, 0)
                except ProcessLookupError:
                    blocker.unlink(missing_ok=True)
                    return
                _time.sleep(0.1)
        try:
            _os.killpg(pgid, 0)
            raise RuntimeError(f'前序 tdx_runtime 进程组（pgid={pgid}）尚未退出，已阻断并发采集')
        except ProcessLookupError:
            blocker.unlink(missing_ok=True)
            return
    blocker.unlink(missing_ok=True)


def _launch_tdx_runtime(target, extra_args, *, timeout):
    """Verify and launch one pinned content-addressed tdx_runtime release in its own process group."""
    import os as _os
    import signal as _sig
    import subprocess
    import time as _time
    from operations import tdx_runtime

    _ensure_no_unreaped_runtime_run()
    if getattr(sys, 'frozen', False):
        version = 'frozen-desktop'
        cmd = [sys.executable, '--mis-tdx-target', target, *(extra_args or [])]
    else:
        try:
            version, _release = tdx_runtime.verified_release(ROOT)
        except (FileNotFoundError, ValueError, OSError):
            if not _in_container_mode():
                raise
            built_version = tdx_runtime.build(ROOT)
            tdx_runtime.activate(ROOT, built_version)
            version, _release = tdx_runtime.verified_release(ROOT)
        cmd = [sys.executable, str(_CODE_ROOT / 'operations/tdx_runtime.py'), 'launch', target, '--version', version]
        if extra_args:
            cmd.extend(['--', *extra_args])
    popen_kwargs = {'cwd': ROOT}
    if sys.platform == 'win32':
        popen_kwargs.update(_win_subprocess_kwargs(new_group=True))
    else:
        popen_kwargs['start_new_session'] = True
    proc = subprocess.Popen(cmd, **popen_kwargs)
    pgid = proc.pid

    def _reap_pgid() -> bool:
        if sys.platform == 'win32':
            try:
                if proc.poll() is not None:
                    return True
                # Kill the entire process tree (/T) so grandchild sync_official.py processes cannot linger.
                subprocess.run(
                    ['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                    capture_output=True, timeout=10, **_win_subprocess_kwargs(),
                )
                proc.wait(timeout=3.0)
                return True
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                    return True
                except Exception:
                    return proc.poll() is not None
        for sig, wait_s in ((_sig.SIGTERM, 3.0), (_sig.SIGKILL, 2.0)):
            try:
                _os.killpg(pgid, sig)
            except ProcessLookupError:
                return True
            except OSError:
                break
            deadline = _time.monotonic() + wait_s
            while _time.monotonic() < deadline:
                try:
                    proc.poll()
                    _os.killpg(pgid, 0)
                except ProcessLookupError:
                    return True
                except OSError:
                    break
                _time.sleep(0.1)
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        try:
            _os.killpg(pgid, 0)
            return False
        except ProcessLookupError:
            return True
        except OSError:
            return False

    try:
        rc = proc.wait(timeout=timeout)
        # 正常退出后同样确认整组无残留后代
        if not _reap_pgid():
            write_json(ROOT / 'data/data_center/runtime-cleanup-blocked.json', {'pgid': pgid, 'target': target, 'blocked_at': now()})
            raise RuntimeError(f'tdx_runtime 主进程退出但进程组仍有残留（pgid={pgid}），已阻断后续任务')
        return version, subprocess.CompletedProcess(cmd, rc)
    except subprocess.TimeoutExpired:
        if not _reap_pgid():
            write_json(ROOT / 'data/data_center/runtime-cleanup-blocked.json', {'pgid': pgid, 'target': target, 'blocked_at': now()})
            raise RuntimeError(f'tdx_runtime 任务超时且进程组未确认退出（pgid={pgid}），已阻断后续任务')
        raise


def container_task(job):
    log=ROOT/'data/data_center/logs'/(job['id']+'.log');log.parent.mkdir(parents=True,exist_ok=True)
    with log.open('w',encoding='utf-8',errors='replace') as stream:
        result=_run_container_compute(['--job-id',job['id']],timeout=3000,stdout_stream=stream)
    if result.returncode:
        lines=log.read_text(encoding='utf-8',errors='replace').strip().splitlines()
        raise ValueError((lines[-1] if lines else '补数或计算失败')+'；详细日志：'+str(log.relative_to(ROOT)))
    return json.loads((ROOT/'data/data_center/results'/(job['id']+'.json')).read_text(encoding='utf-8'))


def maintenance_task(job,day):
    from web.backend.services import data_maintenance as maintenance
    plan=maintenance.preview(ROOT,job['kind'],job.get('options'),day)
    if plan['blocked']:raise ValueError(plan['blocked'])
    if job['kind'] in ('recalculate','validation'):return container_task(job)
    source=job['options']['source'];groups={i['key']:i['count'] for i in plan['diagnosis']['items']}
    results={}
    if source in ('auto','official','desktop'):
        needs_price=groups['price']>0 or job['kind']=='regrab'
        needs_financial=any(groups[k]>0 for k in ('financial','financial_stale','financial_fields')) or plan['diagnosis']['financial_refresh_needed']
        if needs_price:
            selected='official' if source=='auto' else source
            try:results['prices']=execute(dict(job,kind=selected,target_day=job['options']['end'],force=True))
            except Exception as primary:
                if source!='auto':raise
                try:results['prices']=execute(dict(job,kind='desktop',target_day=job['options']['end'],force=True))
                except Exception as backup_error:
                    raise ValueError(f'官网及 Windows 均未通过，未发布原始行情：{primary}；{backup_error}')
        if needs_financial and source!='desktop':results['financial']=execute(dict(job,kind='financial'))
        if source!='auto':
            results['remaining']=maintenance.diagnose(ROOT,job['options']['end'],job['options']['scope'])
            return results
    if job['kind']=='regrab' and source in ('tushare','akshare'):results['inputs']=container_task(job)
    else:results['remaining']=maintenance.diagnose(ROOT,job['options']['end'],job['options']['scope'])
    return results


def _production_market_day_status(root: Path, day: str):
    """Read-only check whether data/market.db market_raw_daily already has complete raw bars for `day`."""
    mdb = (root / 'data/market.db').resolve()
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
        day_rows = int(conn.execute("SELECT COUNT(*) FROM market_raw_daily WHERE trade_date=?", (day,)).fetchone()[0] or 0)
        if day_rows > 0:
            return dict(table='market_raw_daily', day_rows=day_rows)
        return None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def execute(job):
    kind=job['kind'];day=job.get('target_day') or latest_session()
    if kind=='backup':return backup()
    if kind=='bootstrap':
        mdb=ROOT/'data/market.db'
        if mdb.is_file() and mdb.stat().st_size>0:
            raise ValueError('data/market.db 已存在，拒绝重复从零初始化；请直接使用「刷新盘后行情」')
        version,proc=_launch_tdx_runtime('official',['--date',day,'--no-notify'],timeout=3600)
        if proc.returncode!=0:
            raise ValueError('从零初始化采集或验收未通过，请查看通道日志后重试')
        if mdb.is_file() and mdb.stat().st_size>0:
            ensure_backup(day)
        has_history=(ROOT/'data/tdx_local/history/history.sqlite').is_file()
        return publish(
            ROOT,day,channel='official',
            include_history=has_history,
            bootstrap_archives=True,
            runtime_version=version,
            allow_create=True,
        )
    ensure_backup(day)
    if kind in ('repair','recalculate','regrab','validation'):return maintenance_task(job,day)
    if kind=='financial':
        today=datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d')
        version,proc=_launch_tdx_runtime('financial',['--root','data/tdx_local','--start',today,'--end',today],timeout=1800)
        if proc.returncode!=0:
            raise ValueError(f'财务同步未通过（exit={proc.returncode}），正式库未发布')
        return publish(ROOT,date.fromisoformat(today[:4]+'-'+today[4:6]+'-'+today[6:]).isoformat(),financial_only=True,runtime_version=version)
    if kind not in ('official','desktop'):
        raise ValueError(f'不支持的任务类型：{kind}')
    if kind=='official' and not job.get('force'):
        prod_status=_production_market_day_status(ROOT,day)
        if prod_status and prod_status['day_rows']>=1000:
            return dict(
                channel='official',
                as_of=day,
                rows=prod_status['day_rows'],
                published_at=now(),
                database='data/market.db',
                financial_only=False,
                unchanged=True,
                already_up_to_date=True,
                message=f'行情库已是最新交易日（{day}，共 {prod_status["day_rows"]} 条），无需重复采集',
            )
    runtime_args=['--date',day,'--no-notify']
    if kind=='official' and job.get('force'):
        runtime_args.append('--full-backfill')
    version,proc=_launch_tdx_runtime(kind,runtime_args,timeout=1800)
    if proc.returncode!=0:
        raise ValueError('采集或验收未通过，正式库未发布；详见通道报告')
    return publish(ROOT,day,channel=kind,runtime_version=version)


def _active_industry_signature(root: Path):
    """Resolve committed industry pointer version and active CSV SHA256 (cross host/container)."""
    import hashlib
    ind_csv = root / 'stock_industry_base.csv'
    active_ver = None
    user_db = root / 'data/user_data.db'
    if user_db.is_file():
        try:
            with closing(sqlite3.connect(user_db.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as ucon:
                ptr_row = ucon.execute("SELECT value FROM system_settings WHERE key='industry_sync_version'").fetchone()
            if ptr_row and ptr_row[0]:
                raw = str(ptr_row[0])
                ptr = json.loads(raw)
                if isinstance(ptr, dict):
                    active_ver = str(ptr.get('version') or raw)
                    data_root = (root / 'data').resolve()
                    releases_root = (data_root / 'industry_releases').resolve()
                    resolved = None
                    csv_rel = ptr.get('csv_rel')
                    if isinstance(csv_rel, str) and csv_rel and '..' not in Path(csv_rel).parts:
                        cand = (data_root / csv_rel).resolve()
                        if cand.is_relative_to(data_root) and cand.is_file():
                            resolved = cand
                    if resolved is None and isinstance(ptr.get('csv_path'), str) and ptr['csv_path']:
                        raw_p = ptr['csv_path']
                        if Path(raw_p).is_file():
                            resolved = Path(raw_p)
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
                                    resolved = remapped
                    if resolved is not None:
                        ind_csv = resolved
                else:
                    active_ver = raw
        except Exception:
            pass
    ind_sha = hashlib.sha256(ind_csv.read_bytes()).hexdigest() if ind_csv.is_file() else None
    return [active_ver, ind_sha]


def auto_market_pb(day,publication):
    """Independent daily aggregate; earnings validation cannot prevent this job."""
    import hashlib
    marker=ROOT/'data/data_center/market-pb-auto.json'
    signature=None
    try:
        with closing(sqlite3.connect((ROOT/'data/market.db').resolve().as_uri()+'?mode=ro',uri=True)) as db:
            receipts={k:json.loads(v) for k,v in db.execute("SELECT key,value FROM market_metadata WHERE key IN ('financial_receipt','corporate_actions_receipt','capital_receipt')")}
        from scripts.etl.market_aggregate import receipt_fingerprint
        file_paths=[
            _CODE_ROOT/'scripts/etl/market_aggregate.py',
            ROOT/'config/market_aggregate_metadata.json',
            ROOT/'stock_industry_base.csv',
        ]
        signature=hashlib.sha256(json.dumps([day,publication.get('signature'),receipt_fingerprint(receipts),
            _active_industry_signature(ROOT),
            [hashlib.sha256(fp.read_bytes()).hexdigest() if fp.is_file() else None for fp in file_paths]],sort_keys=True).encode()).hexdigest()
        previous=json.loads(marker.read_text(encoding='utf-8')) if marker.exists() else {}
        if previous.get('signature')==signature:
            if previous.get('status')=='ok':return
            if previous.get('checked_at') and (datetime.now().astimezone()-datetime.fromisoformat(previous['checked_at'])).total_seconds()<900:return
        with (ROOT/'data/data_center/market-pb-auto.log').open('w',encoding='utf-8',errors='replace') as stream:
            _run_container_compute(['--auto-market-pb',day],timeout=600,stdout_stream=stream,check=True)
        write_json(marker,dict(signature=signature,status='ok',checked_at=now()))
    except Exception as exc:
        write_json(marker,dict(signature=signature,status='error',message=str(exc),checked_at=now()))
        traceback.print_exc()


def auto_valuation(day,publication):
    """Recompute after accepted data revisions; never collect all financials again."""
    import hashlib,subprocess
    root=ROOT/'data/data_center';marker=root/'valuation-auto.json'
    signature=None
    try:
        obs_db=ROOT/'data/tdx_observation/observation.sqlite'
        latest=None
        if obs_db.is_file() or not _in_container_mode():
            with closing(sqlite3.connect(obs_db.resolve().as_uri()+'?mode=ro',uri=True)) as ledger:
                latest=ledger.execute("SELECT id FROM runs WHERE channel='desktop' AND status='passed' AND baseline=0 AND target_date=? ORDER BY finished_at DESC LIMIT 1",(day,)).fetchone()
        # Include the software model actually running in the container. A host-only
        # edit must never claim an older backend calculated the newer model.
        if _in_container_mode():
            from web.backend.services.valuation_data import MODEL_VERSION
            version=str(MODEL_VERSION).strip()
        else:
            version=subprocess.check_output(['docker','exec','invest_backend','python','-c','from web.backend.services.valuation_data import MODEL_VERSION; print(MODEL_VERSION)'],text=True,timeout=30).strip()
        ind_sig=_active_industry_signature(ROOT)
        signature=(publication.get('signature'),latest[0] if latest else None,day,version,datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat(),ind_sig)
        previous=json.loads(marker.read_text(encoding='utf-8')) if marker.exists() else {}
        if previous.get('signature')==list(signature):
            if previous.get('status')=='ok':return
            if previous.get('checked_at') and (datetime.now().astimezone()-datetime.fromisoformat(previous['checked_at'])).total_seconds()<900:return
        log=root/'valuation-auto.log'
        with log.open('w',encoding='utf-8',errors='replace') as stream:
            _run_container_compute(['--auto-valuation',day],timeout=1800,stdout_stream=stream,check=True)
        entries=[]
        for line in log.read_text(encoding='utf-8',errors='replace').splitlines():
            try:entries.append(json.loads(line))
            except ValueError:continue
        evidence=next((item for item in entries if isinstance(item,dict) and 'evidence_rows' in item and 'errors' in item),{})
        if evidence.get('errors'):raise ValueError('部分独立来源核对未完成，15 分钟后重试；详见 valuation-auto.log')
        write_json(marker,dict(signature=signature,status='ok',checked_at=now()))
    except Exception as exc:
        write_json(marker,dict(signature=signature,status='error',message=str(exc),checked_at=now()))
        raise


def refresh_financial_manifest():
    """Check the official manifest from the existing worker; refresh only revisions.

    The worker timer itself is unchanged. A temporary network failure leaves the
    last accepted financial data intact and does not prevent other queued jobs.
    """
    import urllib.request
    from scripts.etl.tdx_sync.formats import parse_financial_index
    from datetime import timedelta
    folder=ROOT/'data/data_center';marker=folder/'financial-manifest.json';clock=datetime.now(ZoneInfo('Asia/Shanghai'))
    previous=json.loads(marker.read_text(encoding='utf-8')) if marker.exists() else {}
    try:
        checked=datetime.fromisoformat(previous.get('checked_at',''))
        if checked.tzinfo and clock-checked<timedelta(minutes=15):return previous
    except (TypeError,ValueError):pass
    try:
        request=urllib.request.Request('https://data.tdx.com.cn/tdxfin/gpcw.txt?check='+str(int(clock.timestamp())),headers={'User-Agent':'MyInvestmentSystem-TDX-Validation/1','Cache-Control':'no-cache'})
        direct_opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with direct_opener.open(request,timeout=15) as response:blob=response.read(2*1024*1024+1)
        if len(blob)>2*1024*1024:raise ValueError('Financial manifest exceeds size limit')
        index=parse_financial_index(blob);today=clock.strftime('%Y%m%d')
        catalog_db=ROOT/'data/tdx_local/catalog.sqlite'
        if _in_container_mode() and not catalog_db.is_file():
            current={}
        else:
            with closing(sqlite3.connect(catalog_db.resolve().as_uri()+'?mode=ro',uri=True)) as catalog:
                current={r[0]:(r[1],r[2]) for r in catalog.execute("SELECT d.source_key,d.md5,d.bytes FROM downloads d JOIN current_downloads c USING(source,source_key,sha256) WHERE d.source='financial'")}
        changed=[k for k,v in index.items() if '20241231'<=k<=today and current.get(k)!=(v['md5'],v['bytes'])]
        with closing(sqlite3.connect((ROOT/'data/market.db').resolve().as_uri()+'?mode=ro',uri=True)) as database:
            row=database.execute("SELECT value FROM market_metadata WHERE key='financial_receipt'").fetchone()
        receipt=json.loads(row[0]) if row else {}
        if changed or receipt.get('as_of','')<clock.date().isoformat():
            result=execute(dict(kind='financial'))
        else:result=None
        value=dict(status='ok',checked_at=now(),changed_periods=changed,refreshed=bool(result))
    except Exception as exc:
        value=dict(status='error',checked_at=now(),message=str(exc))
    write_json(marker,value)
    return value


def _run_container_sync_industry():
    result=_run_container_compute(['--sync-industry'],timeout=180,capture_output=True,text=True)
    if result.returncode!=0:
        detail=(result.stderr or result.stdout or f'exit={result.returncode}').strip()
        raise RuntimeError(detail[-400:])
    lines=[ln.strip() for ln in (result.stdout or '').splitlines() if ln.strip()]
    if lines:
        try:
            payload=json.loads(lines[-1])
            if isinstance(payload,dict):return payload
        except ValueError:
            pass
    return {'status':'success','message':'行业分类同步完成'}


def process_industry_pull_request():
    """Execute host-side Windows pull + container industry sync requested by UI."""
    import time
    req_path=ROOT/'data/data_center/industry-pull-request.json'
    lock_path=ROOT/'data/data_center/industry-pull.lock'
    lock_path.parent.mkdir(parents=True,exist_ok=True)
    if not req_path.is_file():return
    with lock_path.open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        req=read_optional_json(req_path)
        if not req:return
        status=req.get('status')
        if status=='running':
            req.update(status='error',stage='error',finished_at=now(),updated_epoch=time.time(),
                       message='工作进程中断，Windows 拉取同步未完成，请重试')
            write_json(req_path,req)
            return
        if status!='queued':return
        req.update(status='running',stage='pulling_windows',started_at=now(),updated_epoch=time.time(),
                   message='正在从 Windows 主机拉取 incon.dat 与 tdxhy.cfg...')
        write_json(req_path,req)

    try:
        pull_res=pull_from_windows(ROOT)
        if req.get('auto_sync',True):
            with lock_path.open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                cur=read_optional_json(req_path)
                if cur.get('id')==req.get('id'):
                    cur.update(stage='syncing_industry',updated_epoch=time.time(),
                               message='Windows 文件拉取成功，正在同步全市场行业分类...')
                    write_json(req_path,cur)
            sync_res=_run_container_sync_industry()
            final_msg=sync_res.get('message') or 'Windows 拉取与行业分类同步完成'
            if pull_res.get('tdxhy_warning'):
                final_msg=f"{final_msg}（提示：{pull_res['tdxhy_warning']}）"
            update_fields=dict(status='done',stage='done',finished_at=now(),updated_epoch=time.time(),
                               message=final_msg,result=pull_res,report=sync_res.get('report'))
        else:
            update_fields=dict(status='done',stage='done',finished_at=now(),updated_epoch=time.time(),
                               message='已从 Windows 拉取最新 incon.dat 与 tdxhy.cfg',result=pull_res)
    except Exception as exc:
        traceback.print_exc()
        update_fields=dict(status='error',stage='error',finished_at=now(),updated_epoch=time.time(),
                           message=str(exc))

    with lock_path.open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        cur=read_optional_json(req_path)
        if not cur or cur.get('id')==req.get('id'):
            cur.update(update_fields)
            write_json(req_path,cur)


def auto_industry_sync(day,publication):
    """Best-effort post-close alignment: pull from Windows and sync when new/delisted gap exists."""
    marker=ROOT/'data/data_center/industry-auto.json'
    alignment=compute_industry_market_alignment(ROOT)
    if not alignment.get('available'):return
    if alignment.get('aligned'):
        previous=read_optional_json(marker)
        if not (previous.get('status')=='aligned' and previous.get('day')==day):
            write_json(marker,dict(
                status='aligned',day=day,checked_at=now(),
                industry_count=alignment.get('industry_count'),
                market_active_count=alignment.get('market_active_count'),
            ))
        return

    delisted_evidence = []
    mdb = ROOT / 'data/market.db'
    if mdb.is_file():
        try:
            with closing(sqlite3.connect(mdb.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as mcon:
                has_tbl = mcon.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_aggregate_delisting'"
                ).fetchone()
                if has_tbl:
                    delisted_evidence = [
                        [str(r[0]), str(r[1])]
                        for r in mcon.execute(
                            "SELECT ts_code, effective_date FROM market_aggregate_delisting WHERE effective_date <= ? ORDER BY ts_code",
                            (day,),
                        ).fetchall()
                    ]
        except Exception:
            delisted_evidence = []
    signature=[day,publication.get('signature'),delisted_evidence]
    previous=read_optional_json(marker)
    if previous.get('signature')==signature:
        if previous.get('status')=='ok':return
        if previous.get('checked_at'):
            try:
                if (datetime.now().astimezone()-datetime.fromisoformat(previous['checked_at'])).total_seconds()<900:return
            except ValueError:
                pass

    windows_warning=None
    try:
        pull_from_windows(ROOT)
    except Exception as exc:
        windows_warning=str(exc)

    try:
        sync_res=_run_container_sync_industry()
        write_json(marker,dict(
            signature=signature,status='ok',day=day,checked_at=now(),
            before=dict(missing_new=alignment.get('missing_new_count'),stale_delisted=alignment.get('stale_delisted_count')),
            windows_pull_warning=windows_warning,
            sync_result=sync_res,
        ))
    except Exception as exc:
        write_json(marker,dict(
            signature=signature,status='error',day=day,checked_at=now(),
            windows_pull_warning=windows_warning,message=str(exc),
        ))
        raise


def _existing_market_publication(day: str):
    """Return existing accepted publication metadata from data/market.db if day is already published."""
    mdb = ROOT / 'data/market.db'
    if not mdb.is_file():
        return None
    try:
        with closing(sqlite3.connect(mdb.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as conn:
            row = conn.execute(
                "SELECT source, receipt FROM market_publications "
                "WHERE as_of=? AND source IN ('official','desktop') "
                "ORDER BY CASE source WHEN 'official' THEN 0 ELSE 1 END, id DESC LIMIT 1",
                (day,),
            ).fetchone()
        if not row:
            return None
        receipt = json.loads(row[1]) if row[1] else {}
        return dict(status='unchanged', as_of=day, source=row[0], signature=receipt.get('signature'))
    except Exception:
        return None


def _auto_collect_official_in_container(day: str):
    """In portable container mode, collect & publish official daily prices when day is not yet in market.db."""
    marker = ROOT / 'data/data_center/auto-official.json'
    previous = read_optional_json(marker) or {}
    if previous.get('as_of') == day and previous.get('status') == 'error' and previous.get('checked_at'):
        checked = None
        try:
            checked = datetime.fromisoformat(previous['checked_at'])
        except (TypeError, ValueError):
            checked = None
        if checked is not None and (datetime.now().astimezone() - checked).total_seconds() < 900:
            raise ValueError(previous.get('message') or '前序自动采集失败，15 分钟内暂不重试')
    try:
        result = execute(dict(kind='official', target_day=day))
        write_json(marker, dict(as_of=day, status='ok', checked_at=now(), result=result))
        return result
    except Exception as exc:
        write_json(marker, dict(as_of=day, status='error', checked_at=now(), message=str(exc)))
        raise


def main():
    folder=ROOT/'data/data_center';folder.mkdir(parents=True,exist_ok=True)
    with (folder/'worker.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return
        write_json(folder/'worker.json',dict(status='running',checked_at=now()))
        # 启动接管：执行任何任务前先核实并回收上次中断可能遗留的容器运行 marker 与进程组
        try:
            _ensure_no_unreaped_container_run()
        except Exception as exc:
            traceback.print_exc()
            write_json(folder/'worker.json',dict(status='blocked',message=str(exc),checked_at=now()))
            return
        try:
            _recover_pending_backup_evictions()
        except Exception:
            traceback.print_exc()
        # Handle any queued UI request to pull Windows incon.dat/tdxhy.cfg & sync industry
        try:process_industry_pull_request()
        except Exception:traceback.print_exc()
        # A previous process interruption must not leave an indefinitely running job.
        for job in jobs(ROOT):
            if job['status']=='running':
                job.update(status='error',finished_at=now(),message='工作进程中断，任务结果未知，请检查通道报告后重试')
                write_json(folder/'jobs'/(job['id']+'.json'),job)
        pending=sorted((j for j in jobs(ROOT) if j['status']=='queued'),key=lambda j:j['requested_at'])
        for job in pending:
            job.update(status='running',started_at=now(),message='执行中')
            write_json(folder/'jobs'/(job['id']+'.json'),job)
            try:
                result=execute(job)
                job.update(status='done',result=result,message=('本地行情库初始化与发布完成' if job['kind']=='bootstrap' else ('备份完成：'+result['directory']) if job['kind']=='backup' else ('计算完成；未抓取外部数据' if job['kind']=='recalculate' else '补数处理完成，请查看剩余缺口' if job['kind'] in ('repair','regrab') else '采集验收及正式库发布完成')))
                if job['kind']=='validation':job['message']='独立校验输入已入库；可执行估值重算'
                if job['kind']=='recalculate' and str(result.get('method','')).startswith('tdx-current-v'):job['message']='新行情与财务估值计算完成；未通过的口径单列待验证'
                if isinstance(result,dict) and result.get('already_up_to_date') and result.get('message'):job['message']=str(result['message'])
                inputs=result.get('inputs',result)
                remaining=inputs.get('remaining',{})
                if (result.get('unavailable_count',0) or inputs.get('unsupported') or inputs.get('conflict_count') or inputs.get('fetch_errors')
                        or result.get('evidence',{}).get('errors')
                        or any(remaining.get(key,0) for key in ('valuation_price','valuation_financial'))):
                    job.update(status='warning',message='部分完成，仍有缺失或不支持的输入；请查看任务详情及缺口列表')

            except Exception as exc:
                traceback.print_exc();job.update(status='error',message=str(exc))
            job['finished_at']=now();write_json(folder/'jobs'/(job['id']+'.json'),job)
        policy=json.loads((ROOT/'config/tdx_production.json').read_text(encoding='utf-8'))
        if policy.get('canonical_database'):
            published_result=None
            published_day=None
            if _in_container_mode() and not (ROOT/'data/market.db').is_file():
                write_json(folder/'publication.json',dict(status='waiting',message='等待将 market.db 放入 data/ 目录',checked_at=now()))
                write_json(folder/'worker.json',dict(status='idle',checked_at=now()))
                return
            try:
                _ensure_no_unreaped_runtime_run()
                published_day=latest_session()
                if policy.get('canonical_valuation'):refresh_financial_manifest()
                _ensure_no_unreaped_runtime_run()
                ensure_backup(published_day)
                if _in_container_mode():
                    try:
                        published_result=publish(ROOT,published_day)
                    except (ValueError,sqlite3.OperationalError,FileNotFoundError):
                        try:
                            published_result=publish(ROOT,published_day,channel='desktop')
                        except (ValueError,sqlite3.OperationalError,FileNotFoundError):
                            existing=_existing_market_publication(published_day)
                            if existing is not None:
                                published_result=existing
                            else:
                                published_result=_auto_collect_official_in_container(published_day)
                else:
                    try:published_result=publish(ROOT,published_day)
                    except ValueError:published_result=publish(ROOT,published_day,channel='desktop')
                write_json(folder/'publication.json',dict(status='ok',result=published_result,checked_at=now()))
            except Exception as exc:
                write_json(folder/'publication.json',dict(status='error',message=str(exc),checked_at=now()))
            if published_result is not None and published_day is not None:
                # 先执行整体 PB（含 enrich_missing_metadata 摘牌证据核验入库），再执行行业同步消费最新摘牌证据
                try:auto_market_pb(published_day,published_result)
                except Exception:traceback.print_exc()
                try:auto_industry_sync(published_day,published_result)
                except Exception:traceback.print_exc()
                if policy.get('canonical_valuation'):
                    try:auto_valuation(published_day,published_result)
                    except Exception:traceback.print_exc()
                    # 即使本次 publish unchanged，若当日下游（估值/快照/打分）之前因异常未成功，catchup 内部会按状态与锁幂等补齐
                    try:
                        _run_container_compute(
                            ['--post-publish-catchup', published_day],
                            timeout=1800,
                            check=False,
                        )
                    except Exception:
                        traceback.print_exc()
        write_json(folder/'worker.json',dict(status='idle',checked_at=now()))


def run_loop(poll_interval: int = 10, tick_interval: int = 900, *, install_signals: bool = True, stop_event=None):
    """Portable container/desktop loop: wake up quickly for queued UI jobs and run periodic publish/catchup."""
    import signal as _sig
    import time as _time

    stop = False

    def _should_stop() -> bool:
        return stop or (stop_event is not None and stop_event.is_set())

    def _handle_stop(_signum, _frame):
        nonlocal stop
        stop = True

    if install_signals:
        _sig.signal(_sig.SIGTERM, _handle_stop)
        _sig.signal(_sig.SIGINT, _handle_stop)

    def _market_db_stamp():
        mdb = ROOT / 'data/market.db'
        try:
            st = mdb.stat()
            return (st.st_mtime_ns, st.st_size) if st.st_size > 0 else None
        except OSError:
            return None

    last_run = 0.0
    last_handled_db_stamp = None
    prev_seen_db_stamp = _market_db_stamp()
    while not _should_stop():
        now_mono = _time.monotonic()
        cur_db_stamp = _market_db_stamp()
        # 仅当 market.db 出现/变更且连续两轮 poll 大小与时间稳定（避免 13GB 拷贝中途触发）时立即唤醒
        db_just_ready = (
            cur_db_stamp is not None
            and cur_db_stamp == prev_seen_db_stamp
            and cur_db_stamp != last_handled_db_stamp
        )
        prev_seen_db_stamp = cur_db_stamp
        has_queued = any(j.get('status') == 'queued' for j in jobs(ROOT))
        pull_req = read_optional_json(ROOT / 'data/data_center/industry-pull-request.json')
        has_pull = isinstance(pull_req, dict) and pull_req.get('status') == 'queued'
        if has_queued or has_pull or db_just_ready or (now_mono - last_run) >= tick_interval:
            try:
                main()
            except Exception:
                traceback.print_exc()
            last_run = _time.monotonic()
            last_handled_db_stamp = _market_db_stamp()
            prev_seen_db_stamp = last_handled_db_stamp
        deadline = _time.monotonic() + max(1, int(poll_interval))
        while not _should_stop() and _time.monotonic() < deadline:
            _time.sleep(min(1.0, max(0.1, deadline - _time.monotonic())))


if __name__=='__main__':
    import argparse as _argparse
    _parser = _argparse.ArgumentParser(description='Data center worker')
    _parser.add_argument('--loop', action='store_true', help='Run continuously for portable Docker deployments')
    _parser.add_argument('--poll-interval', type=int, default=10, help='Queue poll interval in seconds (--loop)')
    _parser.add_argument('--tick-interval', type=int, default=900, help='Periodic publish/catchup interval in seconds (--loop)')
    _args = _parser.parse_args()
    if _args.loop:
        run_loop(poll_interval=_args.poll_interval, tick_interval=_args.tick_interval)
    else:
        main()
