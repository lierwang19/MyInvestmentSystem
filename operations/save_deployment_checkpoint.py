#!/usr/bin/env python3
"""Save online SQLite snapshots, code state and image identities before a release."""
from datetime import datetime, timezone
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat as stat_mod
import subprocess
import sys
import threading

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import operations.backup_store as backup_store
from operations.backup_store import (
    BACKUP_ROOT,
    REQUIRED_CHECKPOINT_DEPLOY_FILES,
    REQUIRED_CHECKPOINT_FILES,
    REQUIRED_DBS,
    _fsync_dir_path,
    _fsync_file_path,
    _fsync_tree_bottom_up,
    allocate_backup_dir,
    backup_root_lock,
    ensure_space,
    get_publish_seq,
    prune,
)


def _checkpoint_dir_fingerprint(checkpoint_dir: Path, *, require_readonly: bool = False, reverse: bool = False):
    """提取检查点目录、清单及全部受控文件只读 lstat 指纹（含只读权限位与逆序校验），防范终检期间等长静默篡改。"""
    try:
        root_st = checkpoint_dir.lstat()
    except OSError:
        return None
    if stat_mod.S_ISLNK(root_st.st_mode) or not stat_mod.S_ISDIR(root_st.st_mode):
        return None
    if require_readonly and (stat_mod.S_IMODE(root_st.st_mode) & 0o222) != 0:
        return None

    manifest_path = checkpoint_dir / 'manifest.json'
    try:
        mst = manifest_path.lstat()
    except OSError:
        return None
    if stat_mod.S_ISLNK(mst.st_mode) or not stat_mod.S_ISREG(mst.st_mode):
        return None
    if require_readonly and (stat_mod.S_IMODE(mst.st_mode) & 0o222) != 0:
        return None
    manifest_fp = [mst.st_dev, mst.st_ino, mst.st_mode, mst.st_size, mst.st_mtime_ns, mst.st_ctime_ns]
    try:
        manifest_obj = json.loads(manifest_path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(manifest_obj, dict):
        return None

    rel_paths = set(REQUIRED_DBS) | set(REQUIRED_CHECKPOINT_FILES)
    for item in manifest_obj.get('databases') or []:
        if isinstance(item, dict) and isinstance(item.get('name'), str) and item['name']:
            rel_paths.add(item['name'])
    for item in manifest_obj.get('files') or []:
        if isinstance(item, dict) and isinstance(item.get('path'), str) and item['path']:
            rel_paths.add(item['path'])

    fp = {
        '.': [root_st.st_dev, root_st.st_ino, root_st.st_mode, root_st.st_mtime_ns, root_st.st_ctime_ns],
        'manifest.json': manifest_fp,
    }
    for rel in sorted(rel_paths, reverse=reverse):
        rel_p = Path(rel)
        if not rel or rel_p.is_absolute() or '..' in rel_p.parts:
            return None
        curr = checkpoint_dir
        parts = rel_p.parts
        for idx, part in enumerate(parts):
            if not part or part == '.':
                return None
            curr = curr / part
            try:
                st = curr.lstat()
            except OSError:
                return None
            if idx < len(parts) - 1:
                if stat_mod.S_ISLNK(st.st_mode) or not stat_mod.S_ISDIR(st.st_mode):
                    return None
                if require_readonly and (stat_mod.S_IMODE(st.st_mode) & 0o222) != 0:
                    return None
                fp[f'dir:{"/".join(parts[:idx + 1])}'] = [st.st_dev, st.st_ino, st.st_mode, st.st_mtime_ns, st.st_ctime_ns]
            else:
                if stat_mod.S_ISLNK(st.st_mode) or not stat_mod.S_ISREG(st.st_mode):
                    return None
                if require_readonly and (stat_mod.S_IMODE(st.st_mode) & 0o222) != 0:
                    return None
                fp[rel] = [st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns]

    try:
        mst2 = manifest_path.lstat()
        root_st2 = checkpoint_dir.lstat()
    except OSError:
        return None
    if not stat_mod.S_ISREG(mst2.st_mode) or not stat_mod.S_ISDIR(root_st2.st_mode):
        return None
    if [mst2.st_dev, mst2.st_ino, mst2.st_mode, mst2.st_size, mst2.st_mtime_ns, mst2.st_ctime_ns] != manifest_fp:
        return None
    if [root_st2.st_dev, root_st2.st_ino, root_st2.st_mode, root_st2.st_mtime_ns, root_st2.st_ctime_ns] != fp['.']:
        return None
    return fp


def _write_text_durable(path: Path, text: str) -> None:
    with path.open('w', encoding='utf-8') as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())


def _record_checkpoint_file(staging: Path, rel_path: str) -> dict:
    fpath = staging / rel_path
    with fpath.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    return {'path': rel_path, 'bytes': fpath.stat().st_size, 'sha256': digest}


def main():
    stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    with backup_root_lock(BACKUP_ROOT):
        ensure_space(BACKUP_ROOT)
        folder=allocate_backup_dir(BACKUP_ROOT, 'before-tdx', stamp)
        pub_seq=get_publish_seq(BACKUP_ROOT, folder.name)
        checkpoint_id=folder.name.removeprefix('before-tdx-').lower()
        staging=BACKUP_ROOT/f'.staging-{folder.name}-{os.getpid()}-{threading.get_ident()}'
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True,exist_ok=False)
        staging.chmod(0o700)
        try:
            manifest=dict(manifest_version=2,status='complete',created_at=stamp,checkpoint_id=checkpoint_id,publish_seq=pub_seq,root=str(ROOT),
                git_commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),
                databases=[],images=[],files=[])
            patch_path = staging/'tracked-working-tree.patch'
            patch_path.write_bytes(subprocess.check_output(['git','diff','--binary','HEAD'],cwd=ROOT))
            _fsync_file_path(patch_path)
            manifest['files'].append(_record_checkpoint_file(staging, 'tracked-working-tree.patch'))
            # Explicit deploy files only; never archive .env or credentials.
            for name in REQUIRED_CHECKPOINT_DEPLOY_FILES:
                target=staging/'deploy'/name;target.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(ROOT/name,target)
                _fsync_file_path(target)
                manifest['files'].append(_record_checkpoint_file(staging, f'deploy/{name}'))
            for name in ('market.db','user_data.db'):
                source=ROOT/'data'/name;target=staging/name
                with closing(sqlite3.connect(source.resolve().as_uri()+'?mode=ro',uri=True)) as src:
                    with closing(sqlite3.connect(target)) as dst:src.backup(dst,pages=4096)
                with closing(sqlite3.connect(target.resolve().as_uri()+'?mode=ro',uri=True)) as check:
                    if check.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:raise RuntimeError('Snapshot integrity failed')
                _fsync_file_path(target)
                with target.open('rb') as stream:digest=hashlib.file_digest(stream,'sha256').hexdigest()
                manifest['databases'].append(dict(name=name,bytes=target.stat().st_size,sha256=digest,quick_check='ok'))
                print('Saved '+name,flush=True)
            for container in ('invest_backend','invest_frontend'):
                value=json.loads(subprocess.check_output(['docker','inspect',container]))[0]
                tag='myinvestmentsystem-'+container.removeprefix('invest_')+':before-tdx-'+checkpoint_id
                subprocess.run(['docker','image','tag',value['Image'],tag],check=True)
                manifest['images'].append(dict(container=container,image_id=value['Image'],rollback_tag=tag))
            rollback=dict(services={r['container'].removeprefix('invest_'):dict(image=r['rollback_tag']) for r in manifest['images']})
            _write_text_durable(staging/'rollback.compose.json', json.dumps(rollback,indent=2)+'\n')
            manifest['files'].append(_record_checkpoint_file(staging, 'rollback.compose.json'))
            _write_text_durable(staging/'manifest.json', json.dumps(manifest,indent=2)+'\n')
            _fsync_tree_bottom_up(staging)
            staging.rename(folder)
            _fsync_dir_path(BACKUP_ROOT)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        with backup_store.staged_eviction_scope(BACKUP_ROOT) as evict_tx:
            prune(BACKUP_ROOT, protect={folder}, require_protected_complete=True)
            max_ctime_ns = backup_store._seal_tree_readonly(folder)
            backup_store._wait_for_fs_ctime_tick(BACKUP_ROOT, max_ctime_ns)
            with backup_store._TreeMutationWatcher(folder) as watcher:
                fp_pre = _checkpoint_dir_fingerprint(folder, require_readonly=True)
                post_state = backup_store._inspect_backup_state(folder, verify_hash=True)
                fp_post = _checkpoint_dir_fingerprint(folder, require_readonly=True)
                fp_confirm = _checkpoint_dir_fingerprint(folder, require_readonly=True, reverse=True)
                if (
                    post_state != 'complete'
                    or fp_pre is None
                    or fp_post is None
                    or fp_confirm is None
                    or fp_post != fp_pre
                    or fp_confirm != fp_pre
                    or watcher.has_events()
                ):
                    raise RuntimeError(f'Published checkpoint failed post-prune integrity verification ({post_state}): {folder}')
                evict_tx.commit(pre_commit_check=watcher.assert_clean, suppress_post_commit_errors=True)
        print(folder)


if __name__=='__main__':main()
