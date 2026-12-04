#!/usr/bin/env python3
"""Content-addressed TDX observer releases with verification and atomic activation."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def files(root):
    selected = [root/'scripts/tools'/name for name in
                ('tdx_observation.py',)]
    selected += [root/'config'/name for name in ('tdx_observation.json','tdx_trading_calendar.json')]
    selected += [root/'scripts/etl/tdx_sync'/name for name in
                 ('archive.py','formats.py','shadow.py','sync_official.py','adjust_prices.py',
                  'shares.py','history.py','repository.py','gbbq_keys.hex')]
    selected += sorted((root/'scripts/tools/tdx_desktop').glob('*.py'))
    selected += sorted((root/'scripts/tools/tdx_desktop').glob('*.ps1'))
    return selected


def verify(root, version):
    if not re.fullmatch('[0-9a-f]{64}', version):
        raise ValueError('Invalid release identifier')
    release = root/'data/tdx_runtime/releases'/version
    manifest = json.loads((release/'manifest.json').read_text())
    if hashlib.sha256(encoded(manifest)).hexdigest() != version:
        raise ValueError('Release manifest hash mismatch')
    if manifest['data_root'] != str((root/'data').resolve()):
        raise ValueError('Release belongs to another data root')
    if not (release/'data').is_symlink() or (release/'data').resolve() != (root/'data').resolve():
        raise ValueError('Release data binding changed')
    for name, expected in manifest['files'].items():
        path = Path(name)
        if path.is_absolute() or '..' in path.parts or path.parts[0] not in ('scripts','config'):
            raise ValueError('Invalid release member')
        source = release/path
        if source.is_symlink() or hashlib.sha256(source.read_bytes()).hexdigest() != expected:
            raise ValueError('Release content changed: '+name)
    # Extra modules/bytecode could override the reviewed source; reject them too.
    for folder in ('scripts','config'):
        for path in (release/folder).rglob('*'):
            if path.is_symlink() or (path.is_file() and str(path.relative_to(release)) not in manifest['files']):
                raise ValueError('Unexpected release member')
    return release


def build(root):
    blobs = {str(path.relative_to(root)):path.read_bytes() for path in files(root) if path.is_file()}
    manifest = dict(data_root=str((root/'data').resolve()),
                    files={name:hashlib.sha256(blob).hexdigest() for name,blob in blobs.items()})
    version = hashlib.sha256(encoded(manifest)).hexdigest()
    releases = root/'data/tdx_runtime/releases'
    releases.mkdir(parents=True,exist_ok=True)
    destination = releases/version
    if not destination.exists():
        stage = Path(tempfile.mkdtemp(prefix='.build-',dir=releases))
        try:
            for name,blob in blobs.items():
                target = stage/name
                target.parent.mkdir(parents=True,exist_ok=True)
                target.write_bytes(blob)
                target.chmod(0o444)
            (stage/'manifest.json').write_bytes(encoded(manifest))
            (stage/'manifest.json').chmod(0o444)
            (stage/'data').symlink_to((root/'data').resolve(),target_is_directory=True)
            stage.chmod(0o755)  # Keep release readable by service accounts.
            stage.rename(destination)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    verify(root,version)
    return version


def current(root):
    return json.loads((root/'data/tdx_runtime/current.json').read_text())


def activate(root, version):
    verify(root,version)
    pointer=root/'data/tdx_runtime/current.json'
    previous=current(root)['version'] if pointer.exists() else None
    if version == previous:
        return current(root)
    value=dict(version=version,previous=previous)
    descriptor, name=tempfile.mkstemp(prefix='.activate-',dir=pointer.parent)
    try:
        with os.fdopen(descriptor,'wb') as stream:
            stream.write(encoded(value));stream.flush();os.fsync(stream.fileno())
        os.replace(name,pointer)
    finally:
        if Path(name).exists():Path(name).unlink()
    return value


def verified_release(root=ROOT):
    version=current(root)['version']
    release=verify(root,version)
    return version,release


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('build','verify','activate','rollback','launch'))
    parser.add_argument('target',nargs='?')
    parser.add_argument('--version',dest='pinned_version',default=None)
    args,extra=parser.parse_known_args()
    if extra and args.action != 'launch':parser.error('Unexpected arguments')
    if args.action=='build':
        print(build(ROOT));return
    if args.action=='activate':
        print(json.dumps(activate(ROOT,args.target or '')));return
    if args.action=='rollback':
        previous=current(ROOT).get('previous')
        if not previous:raise ValueError('No previous release available')
        print(json.dumps(activate(ROOT,previous)));return
    if args.pinned_version:
        version=args.pinned_version
        release=verify(ROOT,version)
    else:
        version,release=verified_release(ROOT)
    if args.action=='verify':
        print(json.dumps(dict(version=version,release=str(release))));return
    if args.target not in ('official','desktop','financial','notify','report'):
        parser.error('Launch target must be official, desktop, financial, notify or report')
    # 手动与定时 systemd unit 共用清理门槛：前序采集进程组未确认退出时阻断启动新采集
    if args.target in ('official','desktop','financial'):
        blocker = ROOT / 'data/data_center/runtime-cleanup-blocked.json'
        if blocker.is_file():
            try:
                binfo = json.loads(blocker.read_text(encoding='utf-8'))
                bpgid = int(binfo.get('pgid') or 0)
            except Exception:
                raise ValueError('前序 tdx_runtime 阻断记录损坏，拒绝启动新采集')
            if bpgid > 1:
                try:
                    os.killpg(bpgid, 0)
                    raise ValueError(f'前序 tdx_runtime 进程组（pgid={bpgid}）尚未退出，拒绝启动新采集')
                except ProcessLookupError:
                    blocker.unlink(missing_ok=True)
            else:
                blocker.unlink(missing_ok=True)
    if extra[:1]==['--']:extra=extra[1:]
    tmp_cfg = None
    if args.target=='notify':
        command=[str(release/'scripts/tools/tdx_notifications.py'),'drain']
    elif args.target=='financial':
        command=[str(release/'scripts/etl/tdx_sync/sync_official.py'),'--financial-only']
    else:
        obs_script=release/'scripts/tools/tdx_observation.py'
        command=[str(obs_script)]
        command+=['report'] if args.target=='report' else ['run','--channel',args.target]
        # 兼容历史已激活版本：统一解析 --config <path> 与 --config=<path>，
        # 无法确认禁用通知时中止启动，并由 launcher 捕获信号确保清理临时配置。
        if '--no-notify' in extra:
            try:
                obs_text=obs_script.read_text(encoding='utf-8',errors='replace')
            except OSError:
                obs_text=''
            if '--no-notify' not in obs_text:
                extra=[a for a in extra if a != '--no-notify']
                cfg_src=release/'config/tdx_observation.json'
                cleaned_extra=[]
                i=0
                while i < len(extra):
                    tok=extra[i]
                    if tok == '--config' and i + 1 < len(extra):
                        cfg_src=Path(extra[i + 1])
                        i += 2
                        continue
                    if tok.startswith('--config='):
                        cfg_src=Path(tok.split('=',1)[1])
                        i += 1
                        continue
                    cleaned_extra.append(tok)
                    i += 1
                if not cfg_src.is_file():
                    raise ValueError(f'无法确认旧观察包通知已禁用：配置文件不存在 {cfg_src}')
                cfg_data=json.loads(cfg_src.read_text(encoding='utf-8'))
                cfg_data['notifications']={'enabled':False}
                tmp_dir=ROOT/'data/tdx_runtime/tmp-configs'
                tmp_dir.mkdir(parents=True,exist_ok=True)
                # 启动前回收历史强杀遗留的无效临时配置（对应 PID 已不存在）
                for stale in tmp_dir.glob('tdx-obs-nonotify-*.json'):
                    try:
                        parts=stale.stem.split('-')
                        pid_val=int(parts[-1]) if parts and parts[-1].isdigit() else -1
                        if pid_val > 1:
                            try:
                                os.kill(pid_val, 0)
                                continue
                            except ProcessLookupError:
                                pass
                        stale.unlink(missing_ok=True)
                    except OSError:
                        pass
                fd,tmp_cfg=tempfile.mkstemp(prefix='tdx-obs-nonotify-',suffix=f'-{os.getpid()}.json',dir=str(tmp_dir))
                with os.fdopen(fd,'w',encoding='utf-8') as cf:
                    json.dump(cfg_data,cf,ensure_ascii=False)
                extra=['--config',tmp_cfg,*cleaned_extra]
            os.environ['TDX_DISABLE_NOTIFICATIONS']='1'
    os.environ['PYTHONDONTWRITEBYTECODE']='1'
    os.environ['TDX_RUNTIME_VERSION']=version
    if tmp_cfg is not None:
        import signal as _sig
        import subprocess
        child_holder=[None]
        def _fwd(signum, _frame):
            if child_holder[0] is not None and child_holder[0].poll() is None:
                try:
                    child_holder[0].send_signal(signum)
                except OSError:
                    pass
        prev_term=_sig.signal(_sig.SIGTERM,_fwd)
        prev_int=_sig.signal(_sig.SIGINT,_fwd)
        try:
            proc=subprocess.Popen([sys.executable,*command,*extra])
            child_holder[0]=proc
            rc=proc.wait()
            sys.exit(rc)
        finally:
            _sig.signal(_sig.SIGTERM,prev_term)
            _sig.signal(_sig.SIGINT,prev_int)
            try:
                os.unlink(tmp_cfg)
            except OSError:
                pass
    os.execv(sys.executable,[sys.executable,*command,*extra])


if __name__=='__main__':main()
