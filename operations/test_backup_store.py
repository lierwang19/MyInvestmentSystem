"""备份保留规则：同一天只留最新一份，另留周备，体积超限时先删最老的普通日备。"""
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from operations.backup_store import (
    REQUIRED_CHECKPOINT_DEPLOY_FILES,
    SHANGHAI,
    folder_bytes,
    is_complete_backup,
    prune,
)


def _touch(
    root,
    name,
    payload=b'x',
    *,
    complete=True,
    include_quick_check=True,
    include_rollback=True,
    patch_bytes=b'',
):
    folder = root / name
    folder.mkdir()
    (folder / 'market.db').write_bytes(payload)
    if not complete:
        return folder
    (folder / 'user_data.db').write_bytes(payload)
    dbs = []
    for db_name in ('market.db', 'user_data.db'):
        entry = {
            'name': db_name,
            'bytes': len(payload),
            'sha256': hashlib.sha256(payload).hexdigest(),
        }
        if include_quick_check:
            entry['quick_check'] = 'ok'
        dbs.append(entry)
    manifest = {'status': 'complete', 'databases': dbs}
    if name.startswith('before-') and include_rollback:
        manifest['manifest_version'] = 2
        suffix = name.lower()
        images = [
            {
                'container': 'invest_backend',
                'image_id': 'img-invest_backend',
                'rollback_tag': f'myinvestmentsystem-backend:{suffix}',
            },
            {
                'container': 'invest_frontend',
                'image_id': 'img-invest_frontend',
                'rollback_tag': f'myinvestmentsystem-frontend:{suffix}',
            },
        ]
        manifest['images'] = images
        patch_path = folder / 'tracked-working-tree.patch'
        patch_path.write_bytes(patch_bytes)
        files_meta = [
            {
                'path': 'tracked-working-tree.patch',
                'bytes': len(patch_bytes),
                'sha256': hashlib.sha256(patch_bytes).hexdigest(),
            }
        ]
        for rel in REQUIRED_CHECKPOINT_DEPLOY_FILES:
            dep = folder / 'deploy' / rel
            dep.parent.mkdir(parents=True, exist_ok=True)
            dep_bytes = b'# fixture\n'
            dep.write_bytes(dep_bytes)
            files_meta.append(
                {
                    'path': f'deploy/{rel}',
                    'bytes': len(dep_bytes),
                    'sha256': hashlib.sha256(dep_bytes).hexdigest(),
                }
            )
        rb_bytes = (
            json.dumps(
                {
                    'services': {
                        'backend': {'image': f'myinvestmentsystem-backend:{suffix}'},
                        'frontend': {'image': f'myinvestmentsystem-frontend:{suffix}'},
                    }
                }
            )
            + '\n'
        ).encode('utf-8')
        (folder / 'rollback.compose.json').write_bytes(rb_bytes)
        files_meta.append(
            {
                'path': 'rollback.compose.json',
                'bytes': len(rb_bytes),
                'sha256': hashlib.sha256(rb_bytes).hexdigest(),
            }
        )
        manifest['files'] = files_meta
    (folder / 'manifest.json').write_text(
        json.dumps(manifest),
        encoding='utf-8',
    )
    return folder


def test_prune_keeps_one_per_day_weekly_and_three_checkpoints(tmp_path):
    root = tmp_path / 'backups'
    root.mkdir()
    _touch(root, 'data-center-20261127T090000', b'a')
    _touch(root, 'data-center-20261127T160000', b'b')
    # Same-day incomplete directory must be deleted without evicting intact backup
    _touch(root, 'data-center-20261127T170000', b'broken', complete=False)
    for day in range(18, 27):
        _touch(root, f'data-center-202611{day:02d}T160000')
    _touch(root, 'data-center-20261020T160000')
    _touch(root, 'data-center-20260801T160000')
    for index in range(3):
        _touch(root, f'before-tdx-2026110{index}T000000Z')
    # Legacy checkpoint without quick_check field in manifest must still be kept when valid
    _touch(root, 'before-tdx-20261103T000000Z', include_quick_check=False)
    _touch(root, 'notes-keep', complete=False)
    removed = prune(root, now=datetime(2026, 11, 29, tzinfo=SHANGHAI), max_bytes=10**12)
    names = {p.name for p in root.iterdir()}
    assert 'data-center-20261127T090000' in removed
    assert 'data-center-20261127T170000' in removed
    assert 'data-center-20261127T160000' in names
    assert 'data-center-20261020T160000' in names
    assert 'data-center-20260801T160000' not in names
    assert 'before-tdx-20261100T000000Z' not in names
    assert 'before-tdx-20261103T000000Z' in names
    assert is_complete_backup(root / 'before-tdx-20261103T000000Z', verify_hash=True)
    assert 'notes-keep' in names


def test_size_cap_drops_oldest_ordinary_daily_before_weekly(tmp_path):
    root = tmp_path / 'backups'
    root.mkdir()
    _touch(root, 'data-center-20261125T160000', b'a' * 500)
    _touch(root, 'data-center-20261127T160000', b'b' * 500)
    weekly = _touch(root, 'data-center-20261020T160000', b'c' * 500)
    two_snap_limit = folder_bytes(weekly) * 2 + 16
    prune(root, now=datetime(2026, 11, 29, tzinfo=SHANGHAI), max_bytes=two_snap_limit)
    names = {p.name for p in root.iterdir()}
    assert weekly.name in names
    assert 'data-center-20261127T160000' in names
    assert 'data-center-20261125T160000' not in names


def test_same_length_corruption_cannot_evict_intact_backup(tmp_path):
    root = tmp_path / 'backups'
    root.mkdir()
    intact = _touch(root, 'data-center-20261127T090000', b'abcd')
    corrupted = _touch(root, 'data-center-20261127T160000', b'wxyz')
    # Same-length corruption: file size matches manifest, only SHA-256 content differs
    (corrupted / 'user_data.db').write_bytes(b'XXXX')
    removed = prune(root, now=datetime(2026, 11, 29, tzinfo=SHANGHAI), max_bytes=10**12)
    assert corrupted.name in removed
    assert not corrupted.exists()
    assert intact.exists()
    assert is_complete_backup(intact, verify_hash=True)


def test_transient_oserror_does_not_delete_intact_backup(tmp_path, monkeypatch):
    from operations import backup_store

    root = tmp_path / 'backups'
    root.mkdir()
    intact = _touch(root, 'data-center-20261127T090000', b'abcd')
    real_open = Path.open

    def _flaky_open(self, *args, **kwargs):
        if self.name == 'user_data.db' and self.parent == intact and ('rb' in args or kwargs.get('mode') == 'rb'):
            raise OSError('simulated transient EIO')
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', _flaky_open)
    removed = prune(root, now=datetime(2026, 11, 29, tzinfo=SHANGHAI), max_bytes=10**12)
    assert intact.name not in removed
    assert intact.exists()


def test_allocate_backup_dir_is_monotonic_across_prune(tmp_path):
    from operations.backup_store import allocate_backup_dir

    root = tmp_path / 'backups'
    root.mkdir()
    allocated = []
    for _ in range(5):
        d = allocate_backup_dir(root, 'before-tdx', '20261130T080000Z')
        allocated.append(d.name)
        _touch(root, d.name, b'1234')
        prune(root, now=datetime(2026, 12, 1, tzinfo=SHANGHAI), max_bytes=10**12)

    assert len(set(allocated)) == 5
    assert allocated[-1] == 'before-tdx-20261130T080000Z-000005'
    assert (root / allocated[-1]).is_dir()
    kept = sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith('.'))
    assert kept == allocated[-3:]


def test_non_utf8_manifest_seq_ledger_oserror_and_clock_skew(tmp_path, monkeypatch):
    from operations import backup_store

    root = tmp_path / 'backups'
    root.mkdir()

    # 1. Non-UTF-8 manifest is classified 'corrupt' and cleaned by prune() without escaping UnicodeDecodeError
    bad_dir = root / 'data-center-20261128T080000'
    bad_dir.mkdir()
    (bad_dir / 'manifest.json').write_bytes(b'\xff\xfe\x00\x80')
    assert backup_store._inspect_backup_state(bad_dir, verify_hash=True) == 'corrupt'
    removed = prune(root, now=datetime(2026, 12, 1, tzinfo=SHANGHAI), max_bytes=10**12)
    assert bad_dir.name in removed
    assert not bad_dir.exists()

    # 2. .backup-seq.json read OSError aborts allocate_backup_dir without overwriting/resetting ledger
    first = backup_store.allocate_backup_dir(root, 'before-tdx', '20261130T080000Z')
    assert first.name == 'before-tdx-20261130T080000Z-000001'
    seq_file = root / '.backup-seq.json'
    orig_ledger = seq_file.read_text(encoding='utf-8')
    real_read_text = Path.read_text

    def _fail_seq_read(self, *a, **kw):
        if self == seq_file:
            raise OSError('simulated ledger EIO')
        return real_read_text(self, *a, **kw)

    import pytest
    with monkeypatch.context() as mp:
        mp.setattr(Path, 'read_text', _fail_seq_read)
        with pytest.raises(OSError):
            backup_store.allocate_backup_dir(root, 'before-tdx', '20261130T080000Z')
    assert seq_file.read_text(encoding='utf-8') == orig_ledger

    # 3. Clock skew checkpoint (earlier stamp published later) survives prune via publish_seq + protect
    allocated_dirs = []
    for stamp in ('20261205T080000Z', '20261206T080000Z', '20261207T080000Z'):
        d = backup_store.allocate_backup_dir(root, 'before-tdx', stamp)
        allocated_dirs.append(d)
        _touch(root, d.name, b'ok')
        pseq = backup_store.get_publish_seq(root, d.name)
        mf = json.loads((d / 'manifest.json').read_text(encoding='utf-8'))
        mf['publish_seq'] = pseq
        (d / 'manifest.json').write_text(json.dumps(mf), encoding='utf-8')
    skew = backup_store.allocate_backup_dir(root, 'before-tdx', '20261130T080000Z')
    _touch(root, skew.name, b'skew')
    mf_s = json.loads((skew / 'manifest.json').read_text(encoding='utf-8'))
    mf_s['publish_seq'] = backup_store.get_publish_seq(root, skew.name)
    (skew / 'manifest.json').write_text(json.dumps(mf_s), encoding='utf-8')
    prune(root, now=datetime(2026, 12, 8, tzinfo=SHANGHAI), max_bytes=10**12, protect={skew})
    assert skew.is_dir()
    assert not allocated_dirs[0].exists()


def test_allocate_backup_dir_never_reuses_after_256_key_evictions_and_prune(tmp_path):
    from operations import backup_store

    root = tmp_path / 'backups_r8'
    root.mkdir()

    # 1. Allocate first key, create & prune across >256 distinct keys so old LRU by_key eviction threshold is surpassed
    first_dir = backup_store.allocate_backup_dir(root, 'before-tdx', '20261130T000000Z')
    assert first_dir.name == 'before-tdx-20261130T000000Z-000001'
    _touch(root, first_dir.name, b'init')

    for i in range(1, 265):
        stamp = f'20261201T{i:06d}Z'
        d = backup_store.allocate_backup_dir(root, 'before-tdx', stamp)
        _touch(root, d.name, b'x')
        pseq = backup_store.get_publish_seq(root, d.name)
        mf = json.loads((d / 'manifest.json').read_text(encoding='utf-8'))
        mf['publish_seq'] = pseq
        (d / 'manifest.json').write_text(json.dumps(mf), encoding='utf-8')
        if i % 5 == 0:
            prune(root, now=datetime(2026, 12, 2, tzinfo=SHANGHAI), max_bytes=10**12)

    assert not first_dir.exists()
    reallocated = backup_store.allocate_backup_dir(root, 'before-tdx', '20261130T000000Z')
    assert reallocated.name != first_dir.name
    assert reallocated.name == 'before-tdx-20261130T000000Z-000266'
    assert backup_store.get_publish_seq(root, reallocated.name) == 266

    # 2. Bootstrapping alongside a pre-existing legacy directory carrying publish_seq=7 allocates 000008
    root_legacy = tmp_path / 'backups_legacy'
    root_legacy.mkdir()
    legacy_dir = _touch(root_legacy, 'data-center-20261201T173842', b'old')
    mf_leg = json.loads((legacy_dir / 'manifest.json').read_text(encoding='utf-8'))
    mf_leg['publish_seq'] = 7
    (legacy_dir / 'manifest.json').write_text(json.dumps(mf_leg), encoding='utf-8')
    nxt = backup_store.allocate_backup_dir(root_legacy, 'data-center', '20261201T173842')
    assert nxt.name == 'data-center-20261201T173842-000008'
    assert backup_store.get_publish_seq(root_legacy, nxt.name) == 8

    # 3. Corrupted global_seq in .backup-seq.json fails closed under allocate_backup_dir without overwriting ledger
    import pytest
    bad_ledger = root_legacy / '.backup-seq.json'
    bad_payload = json.dumps({'global_seq': 'bad', 'by_key': {}, 'dir_seq': {}})
    bad_ledger.write_text(bad_payload, encoding='utf-8')
    with pytest.raises(RuntimeError):
        backup_store.allocate_backup_dir(root_legacy, 'before-tdx', '20261201T173842')
    assert bad_ledger.read_text(encoding='utf-8') == bad_payload


def test_r9_ledger_missing_global_seq_and_legacy_migration(tmp_path, monkeypatch):
    import os
    import stat as stat_mod
    import pytest
    from operations import backup_store

    # 1. Existing ledger missing trustworthy global_seq MUST fail closed (never reissue -000001)
    for idx, broken_obj in enumerate((
        {'by_key': {}, 'dir_seq': {}},
        {'dir_seq': {'before-tdx-20261201T010203Z-000001': 1}},
        {'global_seq': 0, 'by_key': {}, 'dir_seq': {}},
        {'by_key': {}},
        {},
    )):
        root = tmp_path / f'broken_{idx}'
        root.mkdir()
        seq_file = root / '.backup-seq.json'
        raw = json.dumps(broken_obj)
        seq_file.write_text(raw, encoding='utf-8')
        with pytest.raises(RuntimeError):
            backup_store.allocate_backup_dir(root, 'before-tdx', '20261201T010203Z')
        assert seq_file.read_text(encoding='utf-8') == raw

    # 2. Recognizable non-empty pure pre-R7 legacy ledger (no dir_seq, valid non-negative int by_key) migrates above high-water mark
    root_mig = tmp_path / 'mig'
    root_mig.mkdir()
    (root_mig / '.backup-seq.json').write_text(
        json.dumps({'by_key': {'before-tdx:20261130T080000Z': 4}}),
        encoding='utf-8',
    )
    fsync_kinds: list[str] = []
    real_fsync = os.fsync

    def _spy_fsync(fd):
        st = os.fstat(fd)
        fsync_kinds.append('dir' if stat_mod.S_ISDIR(st.st_mode) else 'file')
        return real_fsync(fd)

    with monkeypatch.context() as mp:
        mp.setattr(os, 'fsync', _spy_fsync)
        mig_dir = backup_store.allocate_backup_dir(root_mig, 'before-tdx', '20261130T080000Z')
    assert mig_dir.name == 'before-tdx-20261130T080000Z-000006'
    assert backup_store.get_publish_seq(root_mig, mig_dir.name) == 6
    assert 'file' in fsync_kinds and 'dir' in fsync_kinds


def test_r10_strict_ledger_dup_keys_unrecognized_legacy_orphan_staging_and_rollback_completeness(tmp_path, monkeypatch):
    import pytest
    import shutil
    from operations import backup_store

    # 1. Duplicate JSON keys & unrecognized legacy keys MUST fail closed without mutating ledger
    for idx, raw_bad in enumerate((
        '{"by_key":{"unrecognized":0}}',
        '{"by_key":{},"dir_seq":{},"global_seq":20,"global_seq":1}',
        '{"by_key":{"data-center:20261130T120000":1},"extra":true}',
    )):
        root_b = tmp_path / f'r10_bad_{idx}'
        root_b.mkdir()
        sf = root_b / '.backup-seq.json'
        sf.write_text(raw_bad, encoding='utf-8')
        with pytest.raises(RuntimeError):
            backup_store.allocate_backup_dir(root_b, 'before-tdx', '20261201T010203Z')
        assert sf.read_text(encoding='utf-8') == raw_bad

    # 2. Orphaned .staging-* directories are reclaimed by both prune() and ensure_space() before free-space check
    root_stg = tmp_path / 'r10_staging'
    root_stg.mkdir()
    orphans = []
    for k in range(3):
        od = root_stg / f'.staging-data-center-20261201T00000{k}-00000{k+1}-99999'
        od.mkdir()
        (od / 'market.db').write_bytes(b'x' * 4096)
        orphans.append(od)

    def _fake_disk_usage(_p):
        left = sum(backup_store.folder_bytes(o) for o in orphans if o.exists())
        free_bytes = (39 * 1024 ** 3) if left > 0 else (45 * 1024 ** 3)
        return shutil._ntuple_diskusage(100 * 1024 ** 3, 100 * 1024 ** 3 - free_bytes, free_bytes)

    with monkeypatch.context() as mp:
        mp.setattr(shutil, 'disk_usage', _fake_disk_usage)
        backup_store.ensure_space(root_stg)
    assert all(not o.exists() for o in orphans)

    # Also test prune() reclaims orphaned .staging-* directories explicitly
    orphan_prune = root_stg / '.staging-before-tdx-20261201T010000Z-000010-88888'
    orphan_prune.mkdir()
    (orphan_prune / 'market.db').write_bytes(b'orphan')
    removed_prune = prune(root_stg, now=datetime(2026, 12, 2, tzinfo=SHANGHAI), max_bytes=10**12)
    assert orphan_prune.name in removed_prune
    assert not orphan_prune.exists()

    # 3. Incomplete checkpoints missing rollback.compose.json or deploy file NEVER evict valid older checkpoint
    root_ckpt = tmp_path / 'r10_ckpt'
    root_ckpt.mkdir()
    valid_cp = _touch(root_ckpt, 'before-tdx-20261125T000000Z-000001', b'valid', include_rollback=True)
    missing_rb = _touch(root_ckpt, 'before-tdx-20261128T000000Z-000002', b'no-rb', include_rollback=False)
    missing_dep = _touch(root_ckpt, 'before-tdx-20261129T000000Z-000003', b'no-dep', include_rollback=True)
    (missing_dep / 'deploy' / 'compose.workstation.yml').unlink()
    bad_rb = _touch(root_ckpt, 'before-tdx-20261130T000000Z-000004', b'bad-rb', include_rollback=True)
    (bad_rb / 'rollback.compose.json').write_text(json.dumps({'services': {}}), encoding='utf-8')

    assert backup_store._inspect_backup_state(valid_cp, verify_hash=True) == 'complete'
    assert backup_store._inspect_backup_state(missing_rb, verify_hash=True) == 'corrupt'
    assert backup_store._inspect_backup_state(missing_dep, verify_hash=True) == 'corrupt'
    assert backup_store._inspect_backup_state(bad_rb, verify_hash=True) == 'corrupt'

    removed_ckpts = prune(root_ckpt, now=datetime(2026, 12, 2, tzinfo=SHANGHAI), max_bytes=10**12)
    assert valid_cp.is_dir()
    assert missing_rb.name in removed_ckpts and not missing_rb.exists()
    assert missing_dep.name in removed_ckpts and not missing_dep.exists()
    assert bad_rb.name in removed_ckpts and not bad_rb.exists()


def test_r11_ledger_by_key_checkpoint_integrity_and_bottom_up_fsync(tmp_path, monkeypatch):
    import os
    import sqlite3
    import pytest
    from operations import backup_store, save_deployment_checkpoint

    # 1. Current ledger rejects non-standard by_key, bad counters, incomplete schema, and invalid dir_seq while preserving original file
    for idx, raw_bad in enumerate((
        '{"global_seq":1,"by_key":{"unrecognized":0},"dir_seq":{}}',
        '{"global_seq":1,"by_key":{"before-tdx:20261201T010203Z":0},"dir_seq":{}}',
        '{"global_seq":1}',
        '{"global_seq":1,"by_key":{"data-center:20261201T173842":5},"dir_seq":{}}',
        '{"global_seq":1,"by_key":{},"dir_seq":{"bad-dir":1}}',
    )):
        root_b = tmp_path / f'r11_ledger_bad_{idx}'
        root_b.mkdir()
        sf = root_b / '.backup-seq.json'
        sf.write_text(raw_bad, encoding='utf-8')
        with pytest.raises(RuntimeError):
            backup_store.allocate_backup_dir(root_b, 'before-tdx', '20261201T010203Z')
        assert sf.read_text(encoding='utf-8') == raw_bad

    # Transitional valid R7 record (known key + consistent high-water) allocates monotonically and canonicalizes by_key={}
    root_trans = tmp_path / 'r11_ledger_trans'
    root_trans.mkdir()
    sf_trans = root_trans / '.backup-seq.json'
    sf_trans.write_text(
        json.dumps({
            'by_key': {'data-center:20261201T173842': 0},
            'dir_seq': {'data-center-20261201T173842': 1},
            'global_seq': 1,
        }),
        encoding='utf-8',
    )
    next_dir = backup_store.allocate_backup_dir(root_trans, 'data-center', '20261201T180000')
    assert next_dir.name == 'data-center-20261201T180000-000002'
    assert json.loads(sf_trans.read_text(encoding='utf-8'))['by_key'] == {}

    # 2. Truncated patch, truncated deploy file, same-length deploy tamper, and mismatched rollback image NEVER evict valid checkpoint
    root_ck = tmp_path / 'r11_ckpts'
    root_ck.mkdir()
    valid_old = _touch(root_ck, 'before-tdx-20261125T000000Z-000001', b'valid', patch_bytes=b'diff --git a/x b/x\n')

    cp_patch_trunc = _touch(root_ck, 'before-tdx-20261126T000000Z-000002', b'p', patch_bytes=b'diff --git a/x b/x\n')
    (cp_patch_trunc / 'tracked-working-tree.patch').write_bytes(b'')

    cp_dep_trunc = _touch(root_ck, 'before-tdx-20261127T000000Z-000003', b'd')
    (cp_dep_trunc / 'deploy' / 'compose.workstation.yml').write_text('services:\n  back', encoding='utf-8')

    cp_rb_swap = _touch(root_ck, 'before-tdx-20261128T000000Z-000004', b'r')
    rb_bad_doc = {
        'services': {
            'backend': {'image': 'myinvestmentsystem-backend:unrelated-tag'},
            'frontend': {'image': 'myinvestmentsystem-frontend:before-tdx-20261128t000000z-000004'},
        }
    }
    (cp_rb_swap / 'rollback.compose.json').write_text(json.dumps(rb_bad_doc), encoding='utf-8')

    # Even if attacker updates manifest['files'] size/sha to match swapped rollback.compose.json, tag mismatch vs manifest['images'] still rejects
    cp_rb_swap_meta = _touch(root_ck, 'before-tdx-20261129T000000Z-000005', b'm')
    rb_bad_bytes = json.dumps({
        'services': {
            'backend': {'image': 'myinvestmentsystem-backend:unrelated-tag'},
            'frontend': {'image': 'myinvestmentsystem-frontend:before-tdx-20261129t000000z-000005'},
        }
    }).encode('utf-8')
    (cp_rb_swap_meta / 'rollback.compose.json').write_bytes(rb_bad_bytes)
    mf_meta = json.loads((cp_rb_swap_meta / 'manifest.json').read_text(encoding='utf-8'))
    for f_entry in mf_meta['files']:
        if f_entry['path'] == 'rollback.compose.json':
            f_entry['bytes'] = len(rb_bad_bytes)
            f_entry['sha256'] = hashlib.sha256(rb_bad_bytes).hexdigest()
    (cp_rb_swap_meta / 'manifest.json').write_text(json.dumps(mf_meta), encoding='utf-8')

    cp_dep_samelen = _touch(root_ck, 'before-tdx-20261130T000000Z-000006', b's')
    (cp_dep_samelen / 'deploy' / 'web' / 'frontend' / 'nginx.workstation.conf').write_bytes(b'# TAMPER!')

    for bad_cp in (cp_patch_trunc, cp_dep_trunc, cp_rb_swap, cp_rb_swap_meta, cp_dep_samelen):
        assert backup_store._inspect_backup_state(bad_cp, verify_hash=True) == 'corrupt'
    assert backup_store._inspect_backup_state(valid_old, verify_hash=True) == 'complete'

    removed = prune(root_ck, now=datetime(2026, 12, 2, tzinfo=SHANGHAI), max_bytes=10**12)
    assert valid_old.is_dir()
    for bad_cp in (cp_patch_trunc, cp_dep_trunc, cp_rb_swap, cp_rb_swap_meta, cp_dep_samelen):
        assert bad_cp.name in removed and not bad_cp.exists()

    # 3. save_deployment_checkpoint records file hashes and fsyncs entire deploy subtree bottom-up before rename, then BACKUP_ROOT
    proj = tmp_path / 'proj_r11'
    b_root = tmp_path / 'b_root_r11'
    b_root.mkdir()
    (proj / 'data').mkdir(parents=True)
    for db_name in ('market.db', 'user_data.db'):
        c = sqlite3.connect(str(proj / 'data' / db_name))
        c.execute('CREATE TABLE t (id INTEGER PRIMARY KEY)')
        c.execute('INSERT INTO t VALUES (1)')
        c.commit()
        c.close()
    for rel in REQUIRED_CHECKPOINT_DEPLOY_FILES:
        fp = proj / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(f'# {rel}\n', encoding='utf-8')

    monkeypatch.setattr(backup_store, 'BACKUP_ROOT', b_root)
    monkeypatch.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', b_root)
    monkeypatch.setattr(save_deployment_checkpoint, 'ROOT', proj)
    monkeypatch.setattr(
        save_deployment_checkpoint.subprocess,
        'check_output',
        lambda cmd, **kw: (
            'deadbeef\n' if cmd[:2] == ['git', 'rev-parse']
            else (b'diff --git a/a b/a\n' if cmd[:2] == ['git', 'diff'] else json.dumps([{'Image': f'img-{cmd[2]}'}]))
        ),
    )
    monkeypatch.setattr(save_deployment_checkpoint.subprocess, 'run', lambda cmd, **kw: None)

    fsync_paths: list[str] = []
    real_fsync = os.fsync

    def _spy_fsync(fd):
        fsync_paths.append(os.readlink(f'/proc/self/fd/{fd}'))
        return real_fsync(fd)

    with monkeypatch.context() as mp:
        mp.setattr(os, 'fsync', _spy_fsync)
        save_deployment_checkpoint.main()

    cps = [p for p in b_root.iterdir() if p.is_dir() and p.name.startswith('before-')]
    assert len(cps) == 1
    cp_dir = cps[0]
    assert backup_store.is_complete_backup(cp_dir, verify_hash=True)
    mf = json.loads((cp_dir / 'manifest.json').read_text(encoding='utf-8'))
    recorded = {entry['path'] for entry in mf['files']}
    assert {'tracked-working-tree.patch', 'rollback.compose.json'}.issubset(recorded)
    assert all(f'deploy/{rel}' in recorded for rel in REQUIRED_CHECKPOINT_DEPLOY_FILES)

    # Bottom-up dir fsync ordering on staging subtree
    staging_name = next(p for p in fsync_paths if '/.staging-before-' in p and os.path.basename(p).startswith('.staging-'))
    staging_base = str(b_root / staging_name.split('/.staging-')[1].split('/')[0])
    # Extract exact staging root path
    stg_root = str(b_root) + '/.staging-' + staging_name.split('/.staging-')[1].split('/')[0]

    def _last_idx(suffix_path: str) -> int:
        matches = [i for i, p in enumerate(fsync_paths) if p == suffix_path]
        assert matches, f'missing fsync for {suffix_path}; saw {fsync_paths}'
        return matches[-1]

    idx_backend = _last_idx(f'{stg_root}/deploy/web/backend')
    idx_frontend = _last_idx(f'{stg_root}/deploy/web/frontend')
    idx_web = _last_idx(f'{stg_root}/deploy/web')
    idx_deploy = _last_idx(f'{stg_root}/deploy')
    idx_staging = _last_idx(stg_root)
    idx_root = _last_idx(str(b_root))
    assert idx_backend < idx_web and idx_frontend < idx_web
    assert idx_web < idx_deploy < idx_staging < idx_root


def test_r12_dir_seq_strict_legacy_checkpoint_preservation_and_scandir_eio(tmp_path, monkeypatch):
    import errno
    import os
    import sqlite3
    import pytest
    from operations import backup_store, data_center_worker, save_deployment_checkpoint

    # 1. Trailing newline keys, suffix/value mismatches, and duplicate dir_seq values fail closed without modifying file
    for idx, raw_bad in enumerate((
        '{"global_seq":1,"by_key":{},"dir_seq":{"before-tdx-20261201T010203Z-000001\\n":1}}',
        '{"global_seq":1,"by_key":{"before-tdx:20261201T010203Z\\n":0},"dir_seq":{"before-tdx-20261201T010203Z-000001":1}}',
        '{"global_seq":1,"by_key":{},"dir_seq":{"before-tdx-20261201T010203Z-000002":1}}',
        '{"global_seq":2,"by_key":{},"dir_seq":{"data-center-20261201T173842":1,"before-tdx-20261201T010203Z-000001":1}}',
    )):
        root_b = tmp_path / f'r12_ledger_bad_{idx}'
        root_b.mkdir()
        sf = root_b / '.backup-seq.json'
        sf.write_text(raw_bad, encoding='utf-8')
        with pytest.raises(RuntimeError):
            backup_store.allocate_backup_dir(root_b, 'before-tdx', '20261201T010203Z')
        assert sf.read_text(encoding='utf-8') == raw_bad

    # 2. Legacy 9eec033 checkpoint without files/manifest_version is preserved as 'legacy', never deleted by prune(), and migrates cleanly
    root_leg = tmp_path / 'r12_legacy'
    root_leg.mkdir()
    leg_name = 'before-tdx-20261120T080000Z'
    leg_dir = root_leg / leg_name
    leg_dir.mkdir()
    db_bytes = b'SQLite-legacy-ckpt'
    dbs = []
    for db_name in ('market.db', 'user_data.db'):
        (leg_dir / db_name).write_bytes(db_bytes)
        dbs.append({'name': db_name, 'bytes': len(db_bytes), 'sha256': hashlib.sha256(db_bytes).hexdigest()})
    (leg_dir / 'tracked-working-tree.patch').write_bytes(b'diff --git a/z b/z\n')
    for rel in REQUIRED_CHECKPOINT_DEPLOY_FILES:
        dp = leg_dir / 'deploy' / rel
        dp.parent.mkdir(parents=True, exist_ok=True)
        dp.write_text(f'# legacy {rel}\n', encoding='utf-8')
    images = [
        {'container': 'invest_backend', 'image_id': 'img-b', 'rollback_tag': f'myinvestmentsystem-backend:{leg_name.lower()}'},
        {'container': 'invest_frontend', 'image_id': 'img-f', 'rollback_tag': f'myinvestmentsystem-frontend:{leg_name.lower()}'},
    ]
    (leg_dir / 'rollback.compose.json').write_text(
        json.dumps({
            'services': {
                'backend': {'image': images[0]['rollback_tag']},
                'frontend': {'image': images[1]['rollback_tag']},
            }
        }),
        encoding='utf-8',
    )
    (leg_dir / 'manifest.json').write_text(
        json.dumps({
            'created_at': '20261120T080000Z',
            'root': '/opt/myinvestmentsystem',
            'git_commit': '9eec033',
            'databases': dbs,
            'images': images,
        }),
        encoding='utf-8',
    )
    assert backup_store._inspect_backup_state(leg_dir, verify_hash=True) == 'legacy'
    # Also ensure a v2 checkpoint missing 'files' is still 'corrupt' and cleaned
    bad_v2 = root_leg / 'before-tdx-20261121T080000Z-000002'
    bad_v2.mkdir()
    (bad_v2 / 'market.db').write_bytes(db_bytes)
    (bad_v2 / 'user_data.db').write_bytes(db_bytes)
    (bad_v2 / 'manifest.json').write_text(
        json.dumps({'manifest_version': 2, 'status': 'complete', 'databases': dbs, 'images': images}),
        encoding='utf-8',
    )
    assert backup_store._inspect_backup_state(bad_v2, verify_hash=True) == 'corrupt'

    removed_leg = prune(root_leg, now=datetime(2026, 12, 2, tzinfo=SHANGHAI), max_bytes=10**12)
    assert bad_v2.name in removed_leg and not bad_v2.exists()
    assert leg_dir.is_dir()

    # Explicit migration upgrades legacy v1 -> complete v2 cleanly and is idempotent
    assert backup_store.migrate_legacy_checkpoint_manifest(leg_dir) is True
    assert backup_store._inspect_backup_state(leg_dir, verify_hash=True) == 'complete'
    assert json.loads((leg_dir / 'manifest.json').read_text(encoding='utf-8'))['manifest_version'] == 2
    assert backup_store.migrate_legacy_checkpoint_manifest(leg_dir) is False

    # 3. os.scandir EIO during _fsync_tree_bottom_up aborts BOTH checkpoint & worker backup BEFORE staging.rename(folder)
    proj = tmp_path / 'proj_r12'
    b_root = tmp_path / 'b_root_r12'
    b_root.mkdir()
    (proj / 'data').mkdir(parents=True)
    for db_name in ('market.db', 'user_data.db'):
        c = sqlite3.connect(str(proj / 'data' / db_name))
        c.execute('CREATE TABLE t (id INTEGER PRIMARY KEY)')
        c.execute('INSERT INTO t VALUES (1)')
        c.commit()
        c.close()
    for rel in REQUIRED_CHECKPOINT_DEPLOY_FILES:
        fp = proj / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(f'# {rel}\n', encoding='utf-8')

    real_scandir = os.scandir

    def _eio_scandir_web(path='.'):
        if str(path).endswith('/deploy/web'):
            raise OSError(errno.EIO, 'simulated scandir EIO on deploy/web')
        return real_scandir(path)

    with monkeypatch.context() as mp:
        mp.setattr(backup_store, 'BACKUP_ROOT', b_root)
        mp.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', b_root)
        mp.setattr(save_deployment_checkpoint, 'ROOT', proj)
        mp.setattr(
            save_deployment_checkpoint.subprocess,
            'check_output',
            lambda cmd, **kw: (
                'deadbeef\n' if cmd[:2] == ['git', 'rev-parse']
                else (b'diff\n' if cmd[:2] == ['git', 'diff'] else json.dumps([{'Image': f'img-{cmd[2]}'}]))
            ),
        )
        mp.setattr(save_deployment_checkpoint.subprocess, 'run', lambda cmd, **kw: None)
        mp.setattr(os, 'scandir', _eio_scandir_web)
        with pytest.raises(OSError):
            save_deployment_checkpoint.main()

    assert [p for p in b_root.iterdir() if p.name.startswith('before-') or p.name.startswith('.staging-')] == []

    def _eio_scandir_worker(path='.'):
        if '/.staging-data-center-' in str(path):
            raise OSError(errno.EIO, 'simulated worker staging scandir EIO')
        return real_scandir(path)

    with monkeypatch.context() as mp:
        mp.setattr(backup_store, 'BACKUP_ROOT', b_root)
        mp.setattr(data_center_worker, 'ROOT', proj)
        mp.setattr(os, 'scandir', _eio_scandir_worker)
        with pytest.raises(OSError):
            data_center_worker.backup()

    assert [p for p in b_root.iterdir() if p.name.startswith('data-center-') or p.name.startswith('.staging-')] == []


def test_r13_fsync_entry_stat_enoent_and_unhashable_dir_seq_prune(tmp_path, monkeypatch):
    import errno
    import os
    import shutil
    import sqlite3
    import pytest
    from operations import backup_store, data_center_worker, save_deployment_checkpoint

    # 1. DirEntry disappearing between scandir and stat (DT_UNKNOWN -> ENOENT) MUST abort BEFORE rename
    proj = tmp_path / 'proj_r13'
    b_root = tmp_path / 'b_root_r13'
    b_root.mkdir()
    (proj / 'data').mkdir(parents=True)
    for db_name in ('market.db', 'user_data.db'):
        c = sqlite3.connect(str(proj / 'data' / db_name))
        c.execute('CREATE TABLE t (id INTEGER PRIMARY KEY)')
        c.execute('INSERT INTO t VALUES (1)')
        c.commit()
        c.close()
    for rel in REQUIRED_CHECKPOINT_DEPLOY_FILES:
        fp = proj / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(f'# {rel}\n', encoding='utf-8')

    real_scandir = os.scandir

    class _MissingOnStatEntry:
        def __init__(self, inner, vanish: bool):
            self._inner = inner
            self._vanish = vanish
            self.name = inner.name
            self.path = inner.path

        def stat(self, *, follow_symlinks=True):
            if self._vanish:
                raise FileNotFoundError(errno.ENOENT, 'simulated vanished staging entry', self.path)
            return self._inner.stat(follow_symlinks=follow_symlinks)

    class _ScandirCtx:
        def __init__(self, ctx, target_name: str):
            self._ctx = ctx
            self._target_name = target_name

        def __enter__(self):
            entries = self._ctx.__enter__()
            return [_MissingOnStatEntry(e, e.name == self._target_name) for e in entries]

        def __exit__(self, exc_type, exc, tb):
            return self._ctx.__exit__(exc_type, exc, tb)

    def _enoent_scandir_web(path='.'):
        ctx = real_scandir(path)
        if str(path).endswith('/deploy'):
            return _ScandirCtx(ctx, 'web')
        return ctx

    with monkeypatch.context() as mp:
        mp.setattr(backup_store, 'BACKUP_ROOT', b_root)
        mp.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', b_root)
        mp.setattr(save_deployment_checkpoint, 'ROOT', proj)
        mp.setattr(
            save_deployment_checkpoint.subprocess,
            'check_output',
            lambda cmd, **kw: (
                'deadbeef\n' if cmd[:2] == ['git', 'rev-parse']
                else (b'diff\n' if cmd[:2] == ['git', 'diff'] else json.dumps([{'Image': f'img-{cmd[2]}'}]))
            ),
        )
        mp.setattr(save_deployment_checkpoint.subprocess, 'run', lambda cmd, **kw: None)
        mp.setattr(os, 'scandir', _enoent_scandir_web)
        with pytest.raises(FileNotFoundError):
            save_deployment_checkpoint.main()

    assert [p for p in b_root.iterdir() if p.name.startswith('before-') or p.name.startswith('.staging-')] == []

    def _enoent_scandir_market(path='.'):
        ctx = real_scandir(path)
        if '/.staging-data-center-' in str(path) and str(path).endswith(str(Path(path).name)):
            return _ScandirCtx(ctx, 'market.db')
        return ctx

    with monkeypatch.context() as mp:
        mp.setattr(backup_store, 'BACKUP_ROOT', b_root)
        mp.setattr(data_center_worker, 'ROOT', proj)
        mp.setattr(os, 'scandir', _enoent_scandir_market)
        with pytest.raises(FileNotFoundError):
            data_center_worker.backup()

    assert [p for p in b_root.iterdir() if p.name.startswith('data-center-') or p.name.startswith('.staging-')] == []

    # 2. Unhashable dir_seq values ([] / {}) abort strict allocation cleanly AND never break prune() under strict=False
    for idx, bad_val in enumerate(([], {})):
        root_u = tmp_path / f'r13_unhashable_{idx}'
        root_u.mkdir()
        intact = _touch(root_u, 'before-tdx-20261125T000000Z-000001', b'intact')
        corrupt = _touch(root_u, 'data-center-20261126T000000', b'broken', complete=False)
        raw_bad = json.dumps({
            'global_seq': 1,
            'by_key': {},
            'dir_seq': {'before-tdx-20261125T000000Z-000001': bad_val},
        })
        sf = root_u / '.backup-seq.json'
        sf.write_text(raw_bad, encoding='utf-8')
        with pytest.raises(RuntimeError):
            backup_store.allocate_backup_dir(root_u, 'before-tdx', '20261201T010203Z')
        assert sf.read_text(encoding='utf-8') == raw_bad
        removed = prune(root_u, now=datetime(2026, 12, 2, tzinfo=SHANGHAI), max_bytes=10**12)
        assert corrupt.name in removed and not corrupt.exists()
        assert intact.is_dir()


def test_r14_non_utf8_seq_ledger_strict_and_prune(tmp_path):
    import pytest
    from operations import backup_store

    root = tmp_path / 'r14_non_utf8'
    root.mkdir()
    intact = _touch(root, 'before-tdx-20261125T000000Z-000001', b'intact')
    corrupt = _touch(root, 'data-center-20261126T000000', b'broken', complete=False)

    sf = root / '.backup-seq.json'
    raw_bad = b'\xff\xfe'
    sf.write_bytes(raw_bad)

    with pytest.raises(RuntimeError):
        backup_store.allocate_backup_dir(root, 'before-tdx', '20261201T010203Z')
    assert sf.read_bytes() == raw_bad

    assert backup_store._read_seq_ledger(sf, strict=False) == {'global_seq': 0, 'by_key': {}, 'dir_seq': {}}
    removed = prune(root, now=datetime(2026, 12, 2, tzinfo=SHANGHAI), max_bytes=10**12)
    assert corrupt.name in removed and not corrupt.exists()
    assert intact.is_dir()


def test_r19_p1_post_publish_corrupt_backup_and_checkpoint_rejected_without_caching(tmp_path, monkeypatch):
    """R19 P1: equal-length corruption of newly published backup/checkpoint before prune() raises RuntimeError, preserves older healthy snapshots, and NEVER caches corrupt fingerprint."""
    import json
    import sqlite3
    from datetime import datetime
    import pytest
    from operations import backup_store, data_center_worker, save_deployment_checkpoint

    # 1. Worker backup() + ensure_backup()
    w_root = tmp_path / 'r19_worker_root'
    b_root = tmp_path / 'r19_worker_backups'
    w_data = w_root / 'data'
    w_data.mkdir(parents=True)
    b_root.mkdir(parents=True)
    for db_name in ('market.db', 'user_data.db'):
        with sqlite3.connect(w_data / db_name) as c:
            c.execute('CREATE TABLE t(x INT)')
            c.execute('INSERT INTO t VALUES (42)')
            c.commit()
    older_daily = _touch(b_root, 'data-center-20261130T000000', b'older_healthy_daily', complete=True)
    monkeypatch.setattr(backup_store, 'BACKUP_ROOT', b_root)
    monkeypatch.setattr(data_center_worker, 'ROOT', w_root)

    real_prune = backup_store.prune

    def _corrupt_protected_before_prune(root=None, now=None, max_bytes=backup_store.MAX_BYTES, protect=None, require_protected_complete=False):
        for p in (protect or ()):
            udb = Path(p) / 'user_data.db'
            raw = udb.read_bytes()
            udb.write_bytes(b'\x00' * len(raw))  # exact equal-length bit rot!
        return real_prune(root=root, now=now, max_bytes=max_bytes, protect=protect, require_protected_complete=require_protected_complete)

    monkeypatch.setattr(backup_store, 'prune', _corrupt_protected_before_prune)
    with pytest.raises(RuntimeError, match='integrity verification'):
        data_center_worker.ensure_backup('2026-12-01')

    marker = w_data / 'data_center' / 'prepublication-backup.json'
    assert not marker.exists(), 'ensure_backup MUST NOT cache corrupt backup marker'
    assert older_daily.is_dir() and backup_store.is_complete_backup(older_daily, verify_hash=True)

    # 2. save_deployment_checkpoint.main()
    ckpt_proj = tmp_path / 'r19_ckpt_proj'
    ckpt_backups = tmp_path / 'r19_ckpt_backups'
    (ckpt_proj / 'data').mkdir(parents=True)
    (ckpt_proj / 'web' / 'backend').mkdir(parents=True)
    (ckpt_proj / 'web' / 'frontend').mkdir(parents=True)
    ckpt_backups.mkdir(parents=True)
    for rel in backup_store.REQUIRED_CHECKPOINT_DEPLOY_FILES:
        f = ckpt_proj / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f'# {rel}\n', encoding='utf-8')
    for db_name in ('market.db', 'user_data.db'):
        with sqlite3.connect(ckpt_proj / 'data' / db_name) as c:
            c.execute('CREATE TABLE t(x INT)')
            c.execute('INSERT INTO t VALUES (1)')
            c.commit()
    older_ckpt = _touch(ckpt_backups, 'before-tdx-20261125T000000Z-000001', b'older_ckpt', complete=True)
    monkeypatch.setattr(save_deployment_checkpoint, 'ROOT', ckpt_proj)
    monkeypatch.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', ckpt_backups)
    monkeypatch.setattr(
        save_deployment_checkpoint.subprocess,
        'check_output',
        lambda cmd, **kw: (
            'deadbeef' if cmd[:2] == ['git', 'rev-parse']
            else (b'' if cmd[:2] == ['git', 'diff']
                  else json.dumps([{'Image': 'sha256:test'}]))
        ),
    )
    monkeypatch.setattr(save_deployment_checkpoint.subprocess, 'run', lambda *a, **k: None)

    def _corrupt_ckpt_before_prune(root=None, now=None, max_bytes=backup_store.MAX_BYTES, protect=None, require_protected_complete=False):
        for p in (protect or ()):
            rb = Path(p) / 'rollback.compose.json'
            raw = rb.read_bytes()
            rb.write_bytes(b' ' * len(raw))  # equal-length corruption
        return real_prune(root=root, now=now, max_bytes=max_bytes, protect=protect, require_protected_complete=require_protected_complete)

    monkeypatch.setattr(save_deployment_checkpoint, 'prune', _corrupt_ckpt_before_prune)
    with pytest.raises(RuntimeError, match='integrity verification'):
        save_deployment_checkpoint.main()
    assert older_ckpt.is_dir() and backup_store.is_complete_backup(older_ckpt, verify_hash=True)


def test_r20_p1_equal_length_corruption_after_initial_hash_before_prune_eviction_preserves_older_backups(tmp_path, monkeypatch):
    """R20 P1: equal-length mutation occurring right after prune()'s initial state_map hash check (and even post-prune same-tick) aborts before evicting any healthy older daily/checkpoint and never writes prepublication-backup.json."""
    import os
    import pytest
    import sqlite3
    from operations import backup_store, data_center_worker, save_deployment_checkpoint

    def _flip_first_byte(path: Path, preserve_times: bool = False) -> None:
        st = path.stat()
        raw = bytearray(path.read_bytes())
        raw[0] ^= 0xFF
        path.write_bytes(bytes(raw))
        if preserve_times:
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))

    real_inspect = backup_store._inspect_backup_state

    # 1. Worker same-day eviction would delete older_daily unless prune() re-verifies right before healthy eviction
    w_root = tmp_path / 'r20_w_root'
    w_data = w_root / 'data'
    w_data.mkdir(parents=True)
    b_root = tmp_path / 'r20_w_backups'
    b_root.mkdir()
    for db_name in ('market.db', 'user_data.db'):
        with sqlite3.connect(w_data / db_name) as c:
            c.execute('CREATE TABLE t(x INT)')
            c.execute('INSERT INTO t VALUES (1)')
            c.commit()
    older_daily = _touch(b_root, 'data-center-20261201T000000', b'older_same_day_healthy', complete=True)
    monkeypatch.setattr(backup_store, 'BACKUP_ROOT', b_root)
    monkeypatch.setattr(data_center_worker, 'ROOT', w_root)

    class _FrozenWorkerDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 1, 15, 0, 0, tzinfo=tz)

    monkeypatch.setattr(data_center_worker, 'datetime', _FrozenWorkerDatetime)

    injected_worker = set()

    def _corrupt_worker_after_first_complete(path, verify_hash=False):
        res = real_inspect(path, verify_hash=verify_hash)
        p = Path(path)
        if verify_hash and res == 'complete' and p.name != older_daily.name and p not in injected_worker:
            injected_worker.add(p)
            _flip_first_byte(p / 'user_data.db', preserve_times=True)
        return res

    with monkeypatch.context() as mp:
        mp.setattr(backup_store, '_inspect_backup_state', _corrupt_worker_after_first_complete)
        with pytest.raises(RuntimeError, match='integrity verification'):
            data_center_worker.ensure_backup('2026-12-01')

    marker = w_data / 'data_center' / 'prepublication-backup.json'
    assert not marker.exists(), 'ensure_backup MUST NOT write marker for corrupt backup'
    assert older_daily.is_dir() and real_inspect(older_daily, verify_hash=True) == 'complete'

    # 2. Checkpoint: 3 older checkpoints would drop oldest (000001) unless prune() re-verifies right before eviction
    ckpt_proj = tmp_path / 'r20_ckpt_proj'
    ckpt_backups = tmp_path / 'r20_ckpt_backups'
    (ckpt_proj / 'data').mkdir(parents=True)
    (ckpt_proj / 'web' / 'backend').mkdir(parents=True)
    (ckpt_proj / 'web' / 'frontend').mkdir(parents=True)
    ckpt_backups.mkdir(parents=True)
    for rel in backup_store.REQUIRED_CHECKPOINT_DEPLOY_FILES:
        f = ckpt_proj / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f'# {rel}\n', encoding='utf-8')
    for db_name in ('market.db', 'user_data.db'):
        with sqlite3.connect(ckpt_proj / 'data' / db_name) as c:
            c.execute('CREATE TABLE t(x INT)')
            c.execute('INSERT INTO t VALUES (1)')
            c.commit()
    older_ckpts = [
        _touch(ckpt_backups, f'before-tdx-2026112{i}T000000Z-00000{i}', f'ckpt_{i}'.encode(), complete=True)
        for i in (1, 2, 3)
    ]
    older_ckpt_names = {p.name for p in older_ckpts}
    monkeypatch.setattr(save_deployment_checkpoint, 'ROOT', ckpt_proj)
    monkeypatch.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', ckpt_backups)
    monkeypatch.setattr(
        save_deployment_checkpoint.subprocess,
        'check_output',
        lambda cmd, **kw: (
            'deadbeef' if cmd[:2] == ['git', 'rev-parse']
            else (b'' if cmd[:2] == ['git', 'diff']
                  else json.dumps([{'Image': 'sha256:test'}]))
        ),
    )
    monkeypatch.setattr(save_deployment_checkpoint.subprocess, 'run', lambda *a, **k: None)

    injected_ckpt = set()

    def _corrupt_ckpt_after_first_complete(path, verify_hash=False):
        res = real_inspect(path, verify_hash=verify_hash)
        p = Path(path)
        if verify_hash and res == 'complete' and p.name not in older_ckpt_names and p not in injected_ckpt:
            injected_ckpt.add(p)
            _flip_first_byte(p / 'rollback.compose.json', preserve_times=True)
        return res

    with monkeypatch.context() as mp:
        mp.setattr(backup_store, '_inspect_backup_state', _corrupt_ckpt_after_first_complete)
        with pytest.raises(RuntimeError, match='integrity verification'):
            save_deployment_checkpoint.main()

    for old_p in older_ckpts:
        assert old_p.is_dir() and real_inspect(old_p, verify_hash=True) == 'complete'

    # 3. Post-prune mutation preserving mtime (same tick as tmpfs): backup() post-prune hash check still rejects without caching AND rolls back staged same-day older_daily
    monkeypatch.setattr(backup_store, 'BACKUP_ROOT', b_root)
    call_counts = {}
    staged_p3 = []
    rollback_p3 = [0]
    real_p3_stage = backup_store._StagedEvictionTx.stage
    real_p3_rollback = backup_store._StagedEvictionTx.rollback

    def _spy_p3_stage(self, path):
        ok = real_p3_stage(self, path)
        if ok:
            staged_p3.append(Path(path).name)
        return ok

    def _spy_p3_rollback(self):
        rollback_p3[0] += 1
        return real_p3_rollback(self)

    def _corrupt_after_prune_same_tick(path, verify_hash=False):
        res = real_inspect(path, verify_hash=verify_hash)
        p = Path(path)
        if verify_hash and res == 'complete' and p.name != older_daily.name:
            cnt = call_counts.get(p, 0) + 1
            call_counts[p] = cnt
            if cnt == 2:  # 1st=state_map, 2nd=pre-eviction _verify_protected_fresh; mutate right after 2nd!
                _flip_first_byte(p / 'user_data.db', preserve_times=True)
        return res

    with monkeypatch.context() as mp:
        mp.setattr(backup_store, '_inspect_backup_state', _corrupt_after_prune_same_tick)
        mp.setattr(backup_store._StagedEvictionTx, 'stage', _spy_p3_stage)
        mp.setattr(backup_store._StagedEvictionTx, 'rollback', _spy_p3_rollback)
        with pytest.raises(RuntimeError, match='integrity verification'):
            data_center_worker.ensure_backup('2026-12-02')

    assert older_daily.name in staged_p3, 'R20 Part 3 MUST exercise same-day eviction staging'
    assert rollback_p3[0] >= 1, 'R20 Part 3 MUST exercise rollback restoring older_daily'
    assert older_daily.is_dir() and real_inspect(older_daily, verify_hash=True) == 'complete'
    assert not marker.exists(), 'ensure_backup MUST NOT cache marker after post-prune same-tick corruption'


def test_r21_p1_two_phase_staged_eviction_restores_older_backups_on_second_hash_corruption_and_crash(tmp_path, monkeypatch):
    """R21 P1: equal-length corruption after prune()'s 2nd hash check restores all staged older dailies & checkpoints before aborting; uncommitted .evict-* recovers on startup; max_bytes ignores staged eviction dir."""
    import os
    import pytest
    import sqlite3
    from operations import backup_store, data_center_worker, save_deployment_checkpoint

    def _flip_first_byte(path: Path) -> None:
        st = path.stat()
        raw = bytearray(path.read_bytes())
        raw[0] ^= 0xFF
        path.write_bytes(bytes(raw))
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))

    real_inspect = backup_store._inspect_backup_state

    # 1. Worker: older same-day daily exists (would be evicted by by_day!); equal-length corruption after 2nd hash check MUST restore it 1/1
    w_root = tmp_path / 'r21_w_root'
    w_data = w_root / 'data'
    w_data.mkdir(parents=True)
    b_root = tmp_path / 'r21_w_backups'
    b_root.mkdir()
    for db_name in ('market.db', 'user_data.db'):
        with sqlite3.connect(w_data / db_name) as c:
            c.execute('CREATE TABLE t(x INT)')
            c.execute('INSERT INTO t VALUES (1)')
            c.commit()
    older_daily = _touch(b_root, 'data-center-20261201T000000', b'older_same_day_daily', complete=True)
    monkeypatch.setattr(backup_store, 'BACKUP_ROOT', b_root)
    monkeypatch.setattr(data_center_worker, 'ROOT', w_root)

    class _FrozenWorkerDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 1, 15, 0, 0, tzinfo=tz)

    monkeypatch.setattr(data_center_worker, 'datetime', _FrozenWorkerDatetime)

    staged_worker_names = []
    rollback_worker_calls = [0]
    real_tx_stage = backup_store._StagedEvictionTx.stage
    real_tx_rollback = backup_store._StagedEvictionTx.rollback

    def _spy_worker_stage(self, path):
        ok = real_tx_stage(self, path)
        if ok:
            staged_worker_names.append(Path(path).name)
        return ok

    def _spy_worker_rollback(self):
        rollback_worker_calls[0] += 1
        return real_tx_rollback(self)

    w_counts = {}

    def _corrupt_worker_after_second_hash(path, verify_hash=False):
        res = real_inspect(path, verify_hash=verify_hash)
        p = Path(path)
        if verify_hash and res == 'complete' and p.name != older_daily.name:
            cnt = w_counts.get(p, 0) + 1
            w_counts[p] = cnt
            if cnt == 2:  # Right after _verify_protected_fresh()!
                _flip_first_byte(p / 'user_data.db')
        return res

    with monkeypatch.context() as mp:
        mp.setattr(backup_store, '_inspect_backup_state', _corrupt_worker_after_second_hash)
        mp.setattr(backup_store._StagedEvictionTx, 'stage', _spy_worker_stage)
        mp.setattr(backup_store._StagedEvictionTx, 'rollback', _spy_worker_rollback)
        with pytest.raises(RuntimeError, match='integrity verification'):
            data_center_worker.ensure_backup('2026-12-01')

    assert older_daily.name in staged_worker_names, 'worker test MUST actually exercise same-day staging'
    assert rollback_worker_calls[0] >= 1, 'worker test MUST exercise rollback of staged older daily'
    assert not (w_data / 'data_center' / 'prepublication-backup.json').exists()
    assert not [e for e in b_root.iterdir() if e.name.startswith('.evict-')]
    assert older_daily.is_dir() and real_inspect(older_daily, verify_hash=True) == 'complete'

    # 2. Checkpoint: 3 older checkpoints exist; equal-length corruption after 2nd hash check MUST restore all 3/3 checkpoints!
    ckpt_proj = tmp_path / 'r21_ckpt_proj'
    ckpt_backups = tmp_path / 'r21_ckpt_backups'
    (ckpt_proj / 'data').mkdir(parents=True)
    (ckpt_proj / 'web' / 'backend').mkdir(parents=True)
    (ckpt_proj / 'web' / 'frontend').mkdir(parents=True)
    ckpt_backups.mkdir(parents=True)
    for rel in backup_store.REQUIRED_CHECKPOINT_DEPLOY_FILES:
        f = ckpt_proj / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f'# {rel}\n', encoding='utf-8')
    for db_name in ('market.db', 'user_data.db'):
        with sqlite3.connect(ckpt_proj / 'data' / db_name) as c:
            c.execute('CREATE TABLE t(x INT)')
            c.execute('INSERT INTO t VALUES (1)')
            c.commit()
    older_ckpts = [
        _touch(ckpt_backups, f'before-tdx-2026112{i}T000000Z-00000{i}', f'ckpt_{i}'.encode(), complete=True)
        for i in (1, 2, 3)
    ]
    older_ckpt_names = {p.name for p in older_ckpts}
    monkeypatch.setattr(save_deployment_checkpoint, 'ROOT', ckpt_proj)
    monkeypatch.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', ckpt_backups)
    monkeypatch.setattr(
        save_deployment_checkpoint.subprocess,
        'check_output',
        lambda cmd, **kw: (
            'deadbeef' if cmd[:2] == ['git', 'rev-parse']
            else (b'' if cmd[:2] == ['git', 'diff']
                  else json.dumps([{'Image': 'sha256:test'}]))
        ),
    )
    monkeypatch.setattr(save_deployment_checkpoint.subprocess, 'run', lambda *a, **k: None)

    c_counts = {}

    def _corrupt_ckpt_after_second_hash(path, verify_hash=False):
        res = real_inspect(path, verify_hash=verify_hash)
        p = Path(path)
        if verify_hash and res == 'complete' and p.name not in older_ckpt_names:
            cnt = c_counts.get(p, 0) + 1
            c_counts[p] = cnt
            if cnt == 2:
                _flip_first_byte(p / 'rollback.compose.json')
        return res

    staged_ckpt_names = []
    rollback_ckpt_calls = [0]

    def _spy_ckpt_stage(self, path):
        ok = real_tx_stage(self, path)
        if ok:
            staged_ckpt_names.append(Path(path).name)
        return ok

    def _spy_ckpt_rollback(self):
        rollback_ckpt_calls[0] += 1
        return real_tx_rollback(self)

    with monkeypatch.context() as mp:
        mp.setattr(backup_store, '_inspect_backup_state', _corrupt_ckpt_after_second_hash)
        mp.setattr(backup_store._StagedEvictionTx, 'stage', _spy_ckpt_stage)
        mp.setattr(backup_store._StagedEvictionTx, 'rollback', _spy_ckpt_rollback)
        with pytest.raises(RuntimeError, match='integrity verification'):
            save_deployment_checkpoint.main()

    assert older_ckpts[0].name in staged_ckpt_names, 'checkpoint test MUST exercise eviction staging'
    assert rollback_ckpt_calls[0] >= 1
    assert not [e for e in ckpt_backups.iterdir() if e.name.startswith('.evict-')]
    for old_p in older_ckpts:
        assert old_p.is_dir() and real_inspect(old_p, verify_hash=True) == 'complete'

    # 3. Direct prune max_bytes staged exclusion & .evict-* crash recovery (uncommitted restored, .committed deleted)
    r_direct = tmp_path / 'r21_direct'
    r_direct.mkdir()
    d1 = _touch(r_direct, 'data-center-20261130T000000', b'a' * 64, complete=True)
    d2 = _touch(r_direct, 'data-center-20261201T000000', b'b' * 64, complete=True)
    d3 = _touch(r_direct, 'data-center-20261201T120000', b'c' * 64, complete=True)

    # First test max_bytes exact limit covering d1 + d3 (so after by_day stages d2, d1 MUST NOT be over-evicted!)
    exact_two_limit = folder_bytes(d1) + folder_bytes(d3) + folder_bytes(r_direct / '.backup-seq.json')
    removed = prune(
        r_direct,
        now=datetime(2026, 12, 2, tzinfo=SHANGHAI),
        max_bytes=exact_two_limit,
        protect={d3},
        require_protected_complete=True,
    )
    assert d2.name in removed and not d2.exists()
    assert d1.is_dir() and d3.is_dir()
    assert not [e for e in r_direct.iterdir() if e.name.startswith('.evict-')]

    # Crash recovery: uncommitted .evict-99999-1 restores d_uncommitted; committed .evict-99999-2 is deleted without resurrecting d_committed
    ev_uncommitted = r_direct / '.evict-99999-1'
    ev_uncommitted.mkdir()
    d_uncommitted = _touch(ev_uncommitted, 'data-center-20261129T000000', b'recover_me', complete=True)
    ev_committed = r_direct / '.evict-99999-2'
    ev_committed.mkdir()
    _touch(ev_committed, 'data-center-20261001T000000', b'gone', complete=True)
    (ev_committed / '.committed').write_text('committed\n', encoding='utf-8')

    backup_store.reclaim_orphaned_staging(r_direct)
    assert not ev_uncommitted.exists() and not ev_committed.exists()
    assert (r_direct / d_uncommitted.name).is_dir() and is_complete_backup(r_direct / d_uncommitted.name, verify_hash=True)
    assert not (r_direct / 'data-center-20261001T000000').exists()


def test_r22_p1_committed_evict_partial_rmtree_worker_cache_recovery_and_checkpoint_final_fp(tmp_path, monkeypatch):
    """R22 P1: (1) .evict-committed-* interrupted mid-rmtree never resurrects partial backup; (2) worker cache-hit ensure_backup() & startup recover uncommitted .evict-*; (3) checkpoint final check catches equal-length rewrite after 3rd hash read via fingerprint."""
    import os
    import pytest
    import shutil
    import sqlite3
    from operations import backup_store, data_center_worker, save_deployment_checkpoint

    real_rmtree = shutil.rmtree
    real_inspect = backup_store._inspect_backup_state

    # 1. Committed eviction interrupted mid-rmtree AFTER deleting market.db inside staged dir MUST NOT resurrect partial dir
    r_commit = tmp_path / 'r22_commit'
    r_commit.mkdir()
    doomed = _touch(r_commit, 'data-center-20261101T000000', b'doomed', complete=True)
    with backup_store.staged_eviction_scope(r_commit) as tx:
        assert tx.stage(doomed)
        seen_dir_name = []

        def _crash_mid_rmtree(p, *a, **kw):
            seen_dir_name.append(Path(p).name)
            for mdb in Path(p).rglob('market.db'):
                mdb.unlink()
            raise OSError('simulated crash mid rmtree')

        with monkeypatch.context() as mp:
            mp.setattr(backup_store.shutil, 'rmtree', _crash_mid_rmtree)
            with pytest.raises(OSError, match='simulated crash'):
                tx.commit()

    assert seen_dir_name and seen_dir_name[0].startswith('.evict-committed-')
    assert not (r_commit / doomed.name).exists()

    recovered_names = backup_store.recover_staged_evictions(r_commit)
    assert seen_dir_name[0] in recovered_names
    assert not (r_commit / doomed.name).exists(), 'partial committed backup MUST NOT be resurrected'
    assert not [e for e in r_commit.iterdir() if e.name.startswith('.evict-')]

    # 2. Worker ensure_backup() cache hit & startup helper BOTH recover uncommitted .evict-* immediately
    w_root = tmp_path / 'r22_w_root'
    w_data = w_root / 'data'
    w_data.mkdir(parents=True)
    b_root = tmp_path / 'r22_b_root'
    b_root.mkdir()
    cached_daily = _touch(b_root, 'data-center-20261201T000000', b'cached_today', complete=True)
    fp = data_center_worker._backup_dir_fingerprint(cached_daily)
    assert fp is not None
    marker = w_data / 'data_center' / 'prepublication-backup.json'
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps(
            {
                'as_of': '2026-12-01',
                'created_at': '2026-12-01 12:00:00',
                'result': {'directory': str(cached_daily), 'databases': []},
                'verified_fingerprint': fp,
            }
        ),
        encoding='utf-8',
    )
    stranded_evict = b_root / '.evict-77777-1'
    stranded_evict.mkdir()
    stranded_ckpt = _touch(stranded_evict, 'before-tdx-20261125T000000Z-000001', b'stranded_ckpt', complete=True)

    monkeypatch.setattr(backup_store, 'BACKUP_ROOT', b_root)
    monkeypatch.setattr(data_center_worker, 'ROOT', w_root)
    with monkeypatch.context() as mp:
        mp.setattr(data_center_worker, 'backup', lambda: (_ for _ in ()).throw(AssertionError('should hit cache')))
        data_center_worker.ensure_backup('2026-12-01')

    assert not stranded_evict.exists()
    restored_ckpt = b_root / stranded_ckpt.name
    assert restored_ckpt.is_dir() and real_inspect(restored_ckpt, verify_hash=True) == 'complete'

    # Startup path via data_center_worker.main() (auto-publish disabled) also recovers uncommitted .evict-* end-to-end
    (w_root / 'config').mkdir(parents=True, exist_ok=True)
    (w_root / 'config' / 'tdx_production.json').write_text('{"canonical_database": false}', encoding='utf-8')
    stranded_evict2 = b_root / '.evict-77777-2'
    stranded_evict2.mkdir()
    stranded_ckpt2 = _touch(stranded_evict2, 'before-tdx-20261126T000000Z-000002', b'stranded_ckpt2', complete=True)
    with monkeypatch.context() as mp:
        mp.setattr(data_center_worker, 'process_industry_pull_request', lambda: None)
        mp.setattr(data_center_worker, 'jobs', lambda _r: [])
        data_center_worker.main()
    assert not stranded_evict2.exists()
    assert (b_root / stranded_ckpt2.name).is_dir()
    assert real_inspect(b_root / stranded_ckpt2.name, verify_hash=True) == 'complete'

    # 3. Checkpoint final verification rewrites rollback.compose.json (equal length) RIGHT AFTER 3rd hash read -> fingerprint rejects & restores 3/3 older checkpoints!
    ckpt_proj = tmp_path / 'r22_ckpt_proj'
    ckpt_backups = tmp_path / 'r22_ckpt_backups'
    (ckpt_proj / 'data').mkdir(parents=True)
    (ckpt_proj / 'web' / 'backend').mkdir(parents=True)
    (ckpt_proj / 'web' / 'frontend').mkdir(parents=True)
    ckpt_backups.mkdir(parents=True)
    for rel in backup_store.REQUIRED_CHECKPOINT_DEPLOY_FILES:
        f = ckpt_proj / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f'# {rel}\n', encoding='utf-8')
    for db_name in ('market.db', 'user_data.db'):
        with sqlite3.connect(ckpt_proj / 'data' / db_name) as c:
            c.execute('CREATE TABLE t(x INT)')
            c.execute('INSERT INTO t VALUES (1)')
            c.commit()
    older_ckpts = [
        _touch(ckpt_backups, f'before-tdx-2026112{i}T000000Z-00000{i}', f'ckpt_r22_{i}'.encode(), complete=True)
        for i in (1, 2, 3)
    ]
    older_ckpt_names = {p.name for p in older_ckpts}
    monkeypatch.setattr(save_deployment_checkpoint, 'ROOT', ckpt_proj)
    monkeypatch.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', ckpt_backups)
    monkeypatch.setattr(backup_store, 'BACKUP_ROOT', ckpt_backups)
    monkeypatch.setattr(
        save_deployment_checkpoint.subprocess,
        'check_output',
        lambda cmd, **kw: (
            'deadbeef' if cmd[:2] == ['git', 'rev-parse']
            else (b'' if cmd[:2] == ['git', 'diff']
                  else json.dumps([{'Image': 'sha256:test'}]))
        ),
    )
    monkeypatch.setattr(save_deployment_checkpoint.subprocess, 'run', lambda *a, **k: None)

    c_counts = {}

    def _corrupt_after_third_hash_read(path, verify_hash=False):
        res = real_inspect(path, verify_hash=verify_hash)
        p = Path(path)
        if verify_hash and res == 'complete' and p.name not in older_ckpt_names:
            cnt = c_counts.get(p, 0) + 1
            c_counts[p] = cnt
            if cnt == 3:  # Simulate forced chmod equal-length rewrite after 3rd hash read completed before commit!
                rb = p / 'rollback.compose.json'
                st = rb.stat()
                os.chmod(rb, 0o644)
                raw = bytearray(rb.read_bytes())
                raw[0] ^= 0xFF
                rb.write_bytes(bytes(raw))
                os.utime(rb, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
                os.chmod(rb, 0o444)
        return res

    with monkeypatch.context() as mp:
        mp.setattr(backup_store, '_inspect_backup_state', _corrupt_after_third_hash_read)
        with pytest.raises(RuntimeError, match='integrity verification'):
            save_deployment_checkpoint.main()

    assert not [e for e in ckpt_backups.iterdir() if e.name.startswith('.evict-')]
    for old_p in older_ckpts:
        assert old_p.is_dir() and real_inspect(old_p, verify_hash=True) == 'complete'


def test_r23_p1_commit_fsync_eio_rollback_and_post_fp_mid_sample_rewrite(tmp_path, monkeypatch):
    """R23 P1: (1) EIO on parent fsync right after rename to .evict-committed-* rolls back & keeps healthy backup even after recover_staged_evictions(); (2) mid-sampling equal-length rewrite during fp_post (checkpoint unprivileged & 5x forced chmod preserving mtime + worker manifest.json forced chmod) blocks commit & restores healthy backups/checkpoints; (3) 4 sequential sealed runs evict oldest without EACCES."""
    import errno
    import os
    import pytest
    import sqlite3
    from operations import backup_store, save_deployment_checkpoint

    real_inspect = backup_store._inspect_backup_state

    # 1. Parent-dir fsync EIO right after rename to .evict-committed-* rolls back & restores healthy backup
    r_fsync = tmp_path / 'r23_fsync'
    r_fsync.mkdir()
    b_old = _touch(r_fsync, 'data-center-20261101T000000', b'healthy_old', complete=True)
    backup_store._seal_tree_readonly(b_old)
    real_fsync_dir = backup_store._fsync_dir_path

    def _eio_on_commit_parent_fsync(d):
        if Path(d).resolve() == r_fsync.resolve() and any(e.name.startswith('.evict-committed-') for e in r_fsync.iterdir()):
            raise OSError(errno.EIO, 'simulated parent dir fsync EIO on commit')
        return real_fsync_dir(d)

    with monkeypatch.context() as mp:
        mp.setattr(backup_store, '_fsync_dir_path', _eio_on_commit_parent_fsync)
        with pytest.raises(OSError) as err:
            with backup_store.staged_eviction_scope(r_fsync) as tx:
                assert tx.stage(b_old)
                assert any(e.name.startswith('.evict-') for e in r_fsync.iterdir())
                tx.commit()
        assert err.value.errno == errno.EIO

    assert not [e for e in r_fsync.iterdir() if e.name.startswith('.evict-')]
    # Subsequent startup recovery must keep b_old intact and 100% healthy
    backup_store.recover_staged_evictions(r_fsync)
    assert b_old.is_dir() and real_inspect(b_old, verify_hash=True) == 'complete'

    # 2. Mid-sampling rewrite of already-sampled deploy/compose.workstation.yml while market.db is lstat'd in fp_post
    ckpt_proj = tmp_path / 'r23_ckpt_proj'
    ckpt_backups = tmp_path / 'r23_ckpt_backups'
    (ckpt_proj / 'data').mkdir(parents=True)
    (ckpt_proj / 'web' / 'backend').mkdir(parents=True)
    (ckpt_proj / 'web' / 'frontend').mkdir(parents=True)
    ckpt_backups.mkdir(parents=True)
    for rel in backup_store.REQUIRED_CHECKPOINT_DEPLOY_FILES:
        f = ckpt_proj / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f'# {rel}\n', encoding='utf-8')
    for db_name in ('market.db', 'user_data.db'):
        with sqlite3.connect(ckpt_proj / 'data' / db_name) as c:
            c.execute('CREATE TABLE t(x INT)')
            c.execute('INSERT INTO t VALUES (1)')
            c.commit()
    older_ckpts = [
        _touch(ckpt_backups, f'before-tdx-2026112{i}T000000Z-00000{i}', f'ckpt_r23_{i}'.encode(), complete=True)
        for i in (1, 2, 3)
    ]
    monkeypatch.setattr(save_deployment_checkpoint, 'ROOT', ckpt_proj)
    monkeypatch.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', ckpt_backups)
    monkeypatch.setattr(backup_store, 'BACKUP_ROOT', ckpt_backups)
    monkeypatch.setattr(
        save_deployment_checkpoint.subprocess,
        'check_output',
        lambda cmd, **kw: (
            'deadbeef' if cmd[:2] == ['git', 'rev-parse']
            else (b'' if cmd[:2] == ['git', 'diff']
                  else json.dumps([{'Image': 'sha256:test'}]))
        ),
    )
    monkeypatch.setattr(save_deployment_checkpoint.subprocess, 'run', lambda *a, **k: None)

    real_fp = save_deployment_checkpoint._checkpoint_dir_fingerprint
    real_path_lstat = Path.lstat

    def _run_mid_sample_rewrite(force_chmod: bool):
        fp_calls = [0]
        did_mutate = [False]
        perm_blocked = [False]

        def _count_fp(checkpoint_dir, **kw):
            fp_calls[0] += 1
            return real_fp(checkpoint_dir, **kw)

        def _mutate_during_second_fp(self_path):
            st = real_path_lstat(self_path)
            if (
                fp_calls[0] == 2  # Inside fp_post!
                and not did_mutate[0]
                and self_path.name == 'market.db'
                and self_path.parent.parent == ckpt_backups
                and self_path.parent.name.startswith('before-tdx-')
            ):
                did_mutate[0] = True
                target = self_path.parent / 'deploy' / 'compose.workstation.yml'
                if force_chmod:
                    orig_st = real_path_lstat(target)
                    os.chmod(target, 0o644)
                    raw = bytearray(target.read_bytes())
                    raw[0] ^= 0xFF
                    target.write_bytes(bytes(raw))
                    os.utime(target, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))  # preserve mtime; ctime still reveals!
                    os.chmod(target, 0o444)
                else:
                    raw = bytearray(target.read_bytes())
                    raw[0] ^= 0xFF
                    try:
                        target.write_bytes(bytes(raw))  # Blocked by 0o444 seal if unprivileged!
                    except PermissionError:
                        perm_blocked[0] = True
                        raise
            return st

        with monkeypatch.context() as mp:
            mp.setattr(save_deployment_checkpoint, '_checkpoint_dir_fingerprint', _count_fp)
            mp.setattr(Path, 'lstat', _mutate_during_second_fp)
            with pytest.raises(RuntimeError, match='integrity verification'):
                save_deployment_checkpoint.main()
        assert did_mutate[0] is True
        if not force_chmod:
            assert perm_blocked[0] is True
        assert not [e for e in ckpt_backups.iterdir() if e.name.startswith('.evict-')]
        for old_p in older_ckpts:
            assert old_p.is_dir() and real_inspect(old_p, verify_hash=True) == 'complete'

    # Subcase 2a: unprivileged equal-length write blocked by 0o444 seal (skip if running as root euid=0)
    if os.geteuid() != 0:
        _run_mid_sample_rewrite(force_chmod=False)
    # Subcase 2b: forced chmod rewrite preserving mtime during fp_post -> caught reliably across 5 rapid runs via tick barrier + reverse confirm
    for _ in range(5):
        _run_mid_sample_rewrite(force_chmod=True)

    # Subcase 2c: data_center_worker.backup() mid-fp_post forced chmod equal-length rewrite of manifest.json while user_data.db is lstat'd
    from operations import data_center_worker

    w_root = tmp_path / 'r23_worker_proj'
    w_data = w_root / 'data'
    w_data.mkdir(parents=True)
    w_backups = tmp_path / 'r23_worker_backups'
    w_backups.mkdir(parents=True)
    for db_name in ('market.db', 'user_data.db'):
        with sqlite3.connect(w_data / db_name) as c:
            c.execute('CREATE TABLE t(x INT)')
            c.execute('INSERT INTO t VALUES (1)')
            c.commit()
    older_daily = _touch(w_backups, 'data-center-20261130T000000', b'r23_older_daily', complete=True)

    class _FrozenWorkerDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 30, 12, 0, 0, tzinfo=tz)

    real_worker_fp = data_center_worker._backup_dir_fingerprint
    worker_fp_calls = [0]
    worker_did_mutate = [False]

    def _count_worker_fp(backup_dir, **kw):
        worker_fp_calls[0] += 1
        return real_worker_fp(backup_dir, **kw)

    def _mutate_worker_during_second_fp(self_path):
        st = real_path_lstat(self_path)
        if (
            worker_fp_calls[0] == 2  # Inside fp_post!
            and not worker_did_mutate[0]
            and self_path.name == 'user_data.db'
            and self_path.parent.parent == w_backups
            and self_path.parent.name.startswith('data-center-')
        ):
            worker_did_mutate[0] = True
            target = self_path.parent / 'manifest.json'
            orig_st = real_path_lstat(target)
            os.chmod(target, 0o644)
            raw = bytearray(target.read_bytes())
            raw[0] ^= 0xFF
            target.write_bytes(bytes(raw))
            os.utime(target, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
            os.chmod(target, 0o444)
        return st

    with monkeypatch.context() as mp:
        mp.setattr(data_center_worker, 'ROOT', w_root)
        mp.setattr(backup_store, 'BACKUP_ROOT', w_backups)
        mp.setattr(data_center_worker, 'datetime', _FrozenWorkerDatetime)
        mp.setattr(data_center_worker, '_backup_dir_fingerprint', _count_worker_fp)
        mp.setattr(Path, 'lstat', _mutate_worker_during_second_fp)
        with pytest.raises(RuntimeError, match='integrity verification'):
            data_center_worker.backup()
    assert worker_did_mutate[0] is True
    assert not [e for e in w_backups.iterdir() if e.name.startswith('.evict-')]
    assert older_daily.is_dir() and real_inspect(older_daily, verify_hash=True) == 'complete'

    # 3. Pre-populate 3 sealed checkpoints, then run 4 sequential clean sealed releases and verify oldest-first eviction every round
    ckpt_seq_backups = tmp_path / 'r23_seq_backups'
    ckpt_seq_backups.mkdir()
    pre_seeded = [
        _touch(ckpt_seq_backups, f'before-tdx-20261121T000000Z-00000{i}', f'seq_seed_{i}'.encode(), complete=True)
        for i in (1, 2, 3)
    ]
    for p in pre_seeded:
        backup_store._seal_tree_readonly(p)
    monkeypatch.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', ckpt_seq_backups)
    monkeypatch.setattr(backup_store, 'BACKUP_ROOT', ckpt_seq_backups)
    expected_order = [p.name for p in pre_seeded]
    for _ in range(4):
        save_deployment_checkpoint.main()
        kept_ckpts = sorted(p for p in ckpt_seq_backups.iterdir() if p.is_dir() and p.name.startswith('before-tdx-'))
        kept_names = {p.name for p in kept_ckpts}
        new_names = kept_names - set(expected_order)
        assert len(kept_ckpts) == 3
        assert len(new_names) == 1
        assert expected_order[0] not in kept_names
        assert set(expected_order[1:]).issubset(kept_names)
        assert not [e for e in ckpt_seq_backups.iterdir() if e.name.startswith('.evict-')]
        for kp in kept_ckpts:
            assert real_inspect(kp, verify_hash=True) == 'complete'
            assert (kp.lstat().st_mode & 0o222) == 0
            for desc in kp.rglob('*'):
                assert (desc.lstat().st_mode & 0o222) == 0
        expected_order = expected_order[1:] + [next(iter(new_names))]


def test_r24_p1_final_fp_confirm_inotify_ctime_fail_closed_and_persistent_eio_recovery(tmp_path, monkeypatch):
    """R24 P1: (1) mid-fp_confirm & pre-commit forced-chmod rewrites (with mtime preserved) caught by kernel inotify watcher on both checkpoint & worker; (2) _wait_for_fs_ctime_tick is strictly fail-closed on timeout/EIO; (3) persistent EIO across commit fsync + rollback preserves complete .evict-committed-* for recover_staged_evictions() restoration while true post-commit crashes still purge cleanly."""
    import errno
    import os
    import pytest
    import sqlite3
    from operations import backup_store, data_center_worker, save_deployment_checkpoint

    real_inspect = backup_store._inspect_backup_state
    real_path_lstat = Path.lstat
    real_seal = backup_store._seal_tree_readonly
    real_wait = backup_store._wait_for_fs_ctime_tick
    real_fsync_dir = backup_store._fsync_dir_path
    real_path_rename = Path.rename
    real_tx_commit = backup_store._StagedEvictionTx.commit

    def _force_chmod_flip_same_mtime(target: Path) -> None:
        orig_st = real_path_lstat(target)
        os.chmod(target, 0o644)
        raw = bytearray(target.read_bytes())
        raw[0] ^= 0xFF
        target.write_bytes(bytes(raw))
        os.utime(target, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        os.chmod(target, 0o444)

    # Setup isolated checkpoint + worker fixtures
    ckpt_proj = tmp_path / 'r24_ckpt_proj'
    ckpt_backups = tmp_path / 'r24_ckpt_backups'
    (ckpt_proj / 'data').mkdir(parents=True)
    (ckpt_proj / 'web' / 'backend').mkdir(parents=True)
    (ckpt_proj / 'web' / 'frontend').mkdir(parents=True)
    ckpt_backups.mkdir(parents=True)
    for rel in backup_store.REQUIRED_CHECKPOINT_DEPLOY_FILES:
        f = ckpt_proj / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f'# {rel}\n', encoding='utf-8')
    for db_name in ('market.db', 'user_data.db'):
        with sqlite3.connect(ckpt_proj / 'data' / db_name) as c:
            c.execute('CREATE TABLE t(x INT)')
            c.execute('INSERT INTO t VALUES (1)')
            c.commit()
    older_ckpts = [
        _touch(ckpt_backups, f'before-tdx-2026112{i}T000000Z-00000{i}', f'ckpt_r24_{i}'.encode(), complete=True)
        for i in (1, 2, 3)
    ]
    for p in older_ckpts:
        real_seal(p)

    monkeypatch.setattr(
        save_deployment_checkpoint.subprocess,
        'check_output',
        lambda cmd, **kw: (
            'deadbeef' if cmd[:2] == ['git', 'rev-parse']
            else (b'' if cmd[:2] == ['git', 'diff']
                  else json.dumps([{'Image': 'sha256:test'}]))
        ),
    )
    monkeypatch.setattr(save_deployment_checkpoint.subprocess, 'run', lambda *a, **k: None)

    w_root = tmp_path / 'r24_worker_proj'
    w_data = w_root / 'data'
    w_data.mkdir(parents=True)
    w_backups = tmp_path / 'r24_worker_backups'
    w_backups.mkdir(parents=True)
    for db_name in ('market.db', 'user_data.db'):
        with sqlite3.connect(w_data / db_name) as c:
            c.execute('CREATE TABLE t(x INT)')
            c.execute('INSERT INTO t VALUES (1)')
            c.commit()
    older_daily = _touch(w_backups, 'data-center-20261130T000000', b'r24_older_daily', complete=True)
    real_seal(older_daily)

    class _FrozenWorkerDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 30, 12, 0, 0, tzinfo=tz)

    # 1a. Checkpoint: rewrite ALREADY-SAMPLED user_data.db during final fp_confirm while sampling deploy/compose.workstation.yml
    real_ckpt_fp = save_deployment_checkpoint._checkpoint_dir_fingerprint
    ckpt_fp_calls = [0]
    ckpt_did_mutate = [False]

    def _count_ckpt_fp(checkpoint_dir, **kw):
        ckpt_fp_calls[0] += 1
        return real_ckpt_fp(checkpoint_dir, **kw)

    def _mutate_ckpt_during_confirm(self_path):
        st = real_path_lstat(self_path)
        if (
            ckpt_fp_calls[0] == 3  # Inside final reverse fp_confirm after user_data.db was sampled!
            and not ckpt_did_mutate[0]
            and self_path.name == 'compose.workstation.yml'
            and self_path.parent.name == 'deploy'
            and self_path.parent.parent.parent == ckpt_backups
            and self_path.parent.parent.name.startswith('before-tdx-')
        ):
            ckpt_did_mutate[0] = True
            _force_chmod_flip_same_mtime(self_path.parent.parent / 'user_data.db')
        return st

    with monkeypatch.context() as mp:
        mp.setattr(save_deployment_checkpoint, 'ROOT', ckpt_proj)
        mp.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', ckpt_backups)
        mp.setattr(backup_store, 'BACKUP_ROOT', ckpt_backups)
        mp.setattr(save_deployment_checkpoint, '_checkpoint_dir_fingerprint', _count_ckpt_fp)
        mp.setattr(Path, 'lstat', _mutate_ckpt_during_confirm)
        with pytest.raises(RuntimeError, match='integrity verification'):
            save_deployment_checkpoint.main()
    assert ckpt_did_mutate[0] is True
    assert not [e for e in ckpt_backups.iterdir() if e.name.startswith('.evict-')]
    for old_p in older_ckpts:
        assert old_p.is_dir() and real_inspect(old_p, verify_hash=True) == 'complete'

    # 1b. Worker: rewrite ALREADY-SAMPLED user_data.db during final fp_confirm while sampling manifest.json
    real_worker_fp = data_center_worker._backup_dir_fingerprint
    worker_fp_calls = [0]
    worker_did_mutate = [False]

    def _count_worker_fp(backup_dir, **kw):
        worker_fp_calls[0] += 1
        return real_worker_fp(backup_dir, **kw)

    def _mutate_worker_during_confirm(self_path):
        st = real_path_lstat(self_path)
        if (
            worker_fp_calls[0] == 3  # Inside final reverse fp_confirm after user_data.db was sampled!
            and not worker_did_mutate[0]
            and self_path.name == 'manifest.json'
            and self_path.parent.parent == w_backups
            and self_path.parent.name.startswith('data-center-')
        ):
            worker_did_mutate[0] = True
            _force_chmod_flip_same_mtime(self_path.parent / 'user_data.db')
        return st

    with monkeypatch.context() as mp:
        mp.setattr(data_center_worker, 'ROOT', w_root)
        mp.setattr(backup_store, 'BACKUP_ROOT', w_backups)
        mp.setattr(data_center_worker, 'datetime', _FrozenWorkerDatetime)
        mp.setattr(data_center_worker, '_backup_dir_fingerprint', _count_worker_fp)
        mp.setattr(Path, 'lstat', _mutate_worker_during_confirm)
        with pytest.raises(RuntimeError, match='integrity verification'):
            data_center_worker.backup()
    assert worker_did_mutate[0] is True
    assert not [e for e in w_backups.iterdir() if e.name.startswith('.evict-')]
    assert older_daily.is_dir() and real_inspect(older_daily, verify_hash=True) == 'complete'

    # 1c. Mutation AFTER fp_confirm returned, right before evict_tx.commit() executes
    pre_commit_mutated = [False]

    def _mutate_right_before_commit(tx_self, **kw):
        if not pre_commit_mutated[0] and tx_self.root.resolve() == w_backups.resolve():
            candidates = sorted(
                p for p in w_backups.iterdir()
                if p.is_dir() and p.name.startswith('data-center-') and p.name != older_daily.name
            )
            if candidates:
                pre_commit_mutated[0] = True
                _force_chmod_flip_same_mtime(candidates[-1] / 'user_data.db')
        return real_tx_commit(tx_self, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(data_center_worker, 'ROOT', w_root)
        mp.setattr(backup_store, 'BACKUP_ROOT', w_backups)
        mp.setattr(data_center_worker, 'datetime', _FrozenWorkerDatetime)
        mp.setattr(backup_store._StagedEvictionTx, 'commit', _mutate_right_before_commit)
        with pytest.raises(RuntimeError, match='modified during verification/commit'):
            data_center_worker.backup()
    assert pre_commit_mutated[0] is True
    assert not [e for e in w_backups.iterdir() if e.name.startswith('.evict-')]
    assert older_daily.is_dir() and real_inspect(older_daily, verify_hash=True) == 'complete'

    # 1d. Checkpoint mutation AFTER fp_confirm returned, right before evict_tx.commit() executes
    ckpt_pre_commit_mutated = [False]
    older_ckpt_names = {p.name for p in older_ckpts}

    def _mutate_ckpt_right_before_commit(tx_self, **kw):
        if not ckpt_pre_commit_mutated[0] and tx_self.root.resolve() == ckpt_backups.resolve():
            candidates = sorted(
                p for p in ckpt_backups.iterdir()
                if p.is_dir() and p.name.startswith('before-tdx-') and p.name not in older_ckpt_names
            )
            if candidates:
                ckpt_pre_commit_mutated[0] = True
                _force_chmod_flip_same_mtime(candidates[-1] / 'user_data.db')
        return real_tx_commit(tx_self, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(save_deployment_checkpoint, 'ROOT', ckpt_proj)
        mp.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', ckpt_backups)
        mp.setattr(backup_store, 'BACKUP_ROOT', ckpt_backups)
        mp.setattr(backup_store._StagedEvictionTx, 'commit', _mutate_ckpt_right_before_commit)
        with pytest.raises(RuntimeError, match='modified during verification/commit'):
            save_deployment_checkpoint.main()
    assert ckpt_pre_commit_mutated[0] is True
    assert not [e for e in ckpt_backups.iterdir() if e.name.startswith('.evict-')]
    for old_p in older_ckpts:
        assert old_p.is_dir() and real_inspect(old_p, verify_hash=True) == 'complete'

    # 2. _wait_for_fs_ctime_tick fail-closed on stuck clock timeout, EIO probe, and end-to-end checkpoint & worker runs
    tick_dir = tmp_path / 'r24_tick_fail'
    tick_dir.mkdir()
    with backup_store.backup_root_lock(tick_dir):
        probe_file = tick_dir / '.backup.lock'
        future_ns = real_path_lstat(probe_file).st_ctime_ns + 10**12
        with pytest.raises(RuntimeError, match='did not advance'):
            backup_store._wait_for_fs_ctime_tick(tick_dir, future_ns, timeout_s=0.01)

        with monkeypatch.context() as mp:
            def _raise_eio_fchmod(fd, mode):
                raise OSError(errno.EIO, 'simulated fchmod EIO')

            mp.setattr(backup_store.os, 'fchmod', _raise_eio_fchmod)
            with pytest.raises(RuntimeError, match='Failed to confirm filesystem ctime'):
                backup_store._wait_for_fs_ctime_tick(tick_dir, real_path_lstat(probe_file).st_ctime_ns, timeout_s=0.01)

    # End-to-end stuck clock aborts both checkpoint and worker and rolls back staged healthy backups
    with monkeypatch.context() as mp:
        mp.setattr(save_deployment_checkpoint, 'ROOT', ckpt_proj)
        mp.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', ckpt_backups)
        mp.setattr(backup_store, 'BACKUP_ROOT', ckpt_backups)
        mp.setattr(backup_store, '_seal_tree_readonly', lambda p: real_seal(p) + 10**12)
        mp.setattr(backup_store, '_wait_for_fs_ctime_tick', lambda r, c, timeout_s=0.01: real_wait(r, c, timeout_s=0.01))
        with pytest.raises(RuntimeError, match='did not advance'):
            save_deployment_checkpoint.main()
    assert not [e for e in ckpt_backups.iterdir() if e.name.startswith('.evict-')]
    for old_p in older_ckpts:
        assert old_p.is_dir() and real_inspect(old_p, verify_hash=True) == 'complete'

    with monkeypatch.context() as mp:
        mp.setattr(data_center_worker, 'ROOT', w_root)
        mp.setattr(backup_store, 'BACKUP_ROOT', w_backups)
        mp.setattr(data_center_worker, 'datetime', _FrozenWorkerDatetime)
        mp.setattr(backup_store, '_seal_tree_readonly', lambda p: real_seal(p) + 10**12)
        mp.setattr(backup_store, '_wait_for_fs_ctime_tick', lambda r, c, timeout_s=0.01: real_wait(r, c, timeout_s=0.01))
        with pytest.raises(RuntimeError, match='did not advance'):
            data_center_worker.backup()
    assert not [e for e in w_backups.iterdir() if e.name.startswith('.evict-')]
    assert older_daily.is_dir() and real_inspect(older_daily, verify_hash=True) == 'complete'

    # End-to-end probe EIO aborts both checkpoint and worker and rolls back staged healthy backups
    def _raise_eio_fchmod_e2e(fd, mode):
        raise OSError(errno.EIO, 'simulated e2e fchmod EIO')

    with monkeypatch.context() as mp:
        mp.setattr(save_deployment_checkpoint, 'ROOT', ckpt_proj)
        mp.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', ckpt_backups)
        mp.setattr(backup_store, 'BACKUP_ROOT', ckpt_backups)
        mp.setattr(backup_store.os, 'fchmod', _raise_eio_fchmod_e2e)
        with pytest.raises(RuntimeError, match='Failed to confirm filesystem ctime'):
            save_deployment_checkpoint.main()
    assert not [e for e in ckpt_backups.iterdir() if e.name.startswith('.evict-')]
    for old_p in older_ckpts:
        assert old_p.is_dir() and real_inspect(old_p, verify_hash=True) == 'complete'

    with monkeypatch.context() as mp:
        mp.setattr(data_center_worker, 'ROOT', w_root)
        mp.setattr(backup_store, 'BACKUP_ROOT', w_backups)
        mp.setattr(data_center_worker, 'datetime', _FrozenWorkerDatetime)
        mp.setattr(backup_store.os, 'fchmod', _raise_eio_fchmod_e2e)
        with pytest.raises(RuntimeError, match='Failed to confirm filesystem ctime'):
            data_center_worker.backup()
    assert not [e for e in w_backups.iterdir() if e.name.startswith('.evict-')]
    assert older_daily.is_dir() and real_inspect(older_daily, verify_hash=True) == 'complete'

    # 3. Persistent EIO spanning commit parent fsync AND rollback renames must preserve .evict-committed-* until recovery
    r_persist = tmp_path / 'r24_persist_eio'
    r_persist.mkdir()
    b1 = _touch(r_persist, 'data-center-20261101T000000', b'persist_1', complete=True)
    b2 = _touch(r_persist, 'data-center-20261102T000000', b'persist_2', complete=True)
    real_seal(b1)
    real_seal(b2)

    def _persistent_fsync_eio(d):
        if Path(d).resolve() == r_persist.resolve() and any(e.name.startswith('.evict-committed-') for e in r_persist.iterdir()):
            raise OSError(errno.EIO, 'persistent parent fsync EIO')
        return real_fsync_dir(d)

    def _persistent_rename_eio(self_p, target):
        if (
            self_p.parent.resolve() == r_persist.resolve() and self_p.name.startswith('.evict-committed-')
        ) or (
            self_p.parent.parent.resolve() == r_persist.resolve() and self_p.parent.name.startswith('.evict-committed-')
        ):
            raise OSError(errno.EIO, 'persistent rollback rename EIO')
        return real_path_rename(self_p, target)

    with monkeypatch.context() as mp:
        mp.setattr(backup_store, '_fsync_dir_path', _persistent_fsync_eio)
        mp.setattr(Path, 'rename', _persistent_rename_eio)
        with pytest.raises(OSError) as err:
            with backup_store.staged_eviction_scope(r_persist) as tx:
                assert tx.stage(b1)
                assert tx.stage(b2)
                tx.commit()
        assert err.value.errno == errno.EIO
        assert tx.committed is False

    committed_leftovers = [e for e in r_persist.iterdir() if e.name.startswith('.evict-committed-')]
    assert len(committed_leftovers) == 1
    assert (committed_leftovers[0] / b1.name).is_dir() and (committed_leftovers[0] / b2.name).is_dir()

    # Transient 'unreadable' during recovery must stay hands-off
    with monkeypatch.context() as mp:
        mp.setattr(backup_store, '_inspect_backup_state', lambda *a, **k: 'unreadable')
        assert backup_store.recover_staged_evictions(r_persist) == []
    assert committed_leftovers[0].is_dir()

    # Once faults clear, startup recovery via data_center_worker.main() restores 2/2 complete sealed backups end-to-end
    (w_root / 'config').mkdir(parents=True, exist_ok=True)
    (w_root / 'config' / 'tdx_production.json').write_text('{"canonical_database": false}', encoding='utf-8')
    with monkeypatch.context() as mp:
        mp.setattr(data_center_worker, 'ROOT', w_root)
        mp.setattr(backup_store, 'BACKUP_ROOT', r_persist)
        mp.setattr(data_center_worker, 'process_industry_pull_request', lambda: None)
        mp.setattr(data_center_worker, 'jobs', lambda _r: [])
        data_center_worker.main()
    assert not [e for e in r_persist.iterdir() if e.name.startswith('.evict-')]
    for b_item in (b1, b2):
        assert b_item.is_dir() and real_inspect(b_item, verify_hash=True) == 'complete'
        assert (b_item.lstat().st_mode & 0o222) == 0
        for desc in b_item.rglob('*'):
            assert (desc.lstat().st_mode & 0o222) == 0

    # True post-commit crash immediately as rmtree begins still deletes .evict-committed-* without resurrecting children
    r_after = tmp_path / 'r24_post_commit'
    r_after.mkdir()
    c1 = _touch(r_after, 'data-center-20261103T000000', b'doomed_1', complete=True)
    c2 = _touch(r_after, 'data-center-20261104T000000', b'doomed_2', complete=True)
    real_seal(c1)
    real_seal(c2)
    with backup_store.staged_eviction_scope(r_after) as tx_after:
        assert tx_after.stage(c1)
        assert tx_after.stage(c2)
        with monkeypatch.context() as mp:
            mp.setattr(backup_store.shutil, 'rmtree', lambda *a, **k: (_ for _ in ()).throw(OSError('immediate crash')))
            with pytest.raises(OSError, match='immediate crash'):
                tx_after.commit()
        assert tx_after.committed is True

    purged = backup_store.recover_staged_evictions(r_after)
    assert any(name.startswith('.evict-committed-') for name in purged)
    assert not c1.exists() and not c2.exists()
    assert not [e for e in r_after.iterdir() if e.name.startswith('.evict-')]


def test_r25_p1_commit_fsync_event_scandir_eio_lock_symlink_and_unlink_eio_seal(tmp_path, monkeypatch):
    """R25 P1/P2: (1) mutation during commit parent fsync after rename aborts & rolls back on both checkpoint & worker; (2) scandir(deploy/) EIO aborts watcher & seal with rollback; (3) .backup.lock symlink rejected on lock open, ctime probe & mid-lock swap; (4) first manifest.json unlink EIO preserves recursive readonly seal upon recovery."""
    import errno
    import os
    import pytest
    import sqlite3
    from operations import backup_store, data_center_worker, save_deployment_checkpoint

    real_inspect = backup_store._inspect_backup_state
    real_path_lstat = Path.lstat
    real_seal = backup_store._seal_tree_readonly
    real_fsync_dir = backup_store._fsync_dir_path
    real_scandir = os.scandir
    real_unlink = Path.unlink

    def _force_chmod_flip_same_mtime(target: Path) -> None:
        orig_st = real_path_lstat(target)
        os.chmod(target, 0o644)
        raw = bytearray(target.read_bytes())
        raw[0] ^= 0xFF
        target.write_bytes(bytes(raw))
        os.utime(target, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        os.chmod(target, 0o444)

    def _assert_tree_sealed(root_dir: Path) -> None:
        assert (root_dir.lstat().st_mode & 0o222) == 0
        for desc in root_dir.rglob('*'):
            assert (desc.lstat().st_mode & 0o222) == 0

    # Fixtures
    ckpt_proj = tmp_path / 'r25_ckpt_proj'
    ckpt_backups = tmp_path / 'r25_ckpt_backups'
    (ckpt_proj / 'data').mkdir(parents=True)
    (ckpt_proj / 'web' / 'backend').mkdir(parents=True)
    (ckpt_proj / 'web' / 'frontend').mkdir(parents=True)
    ckpt_backups.mkdir(parents=True)
    for rel in backup_store.REQUIRED_CHECKPOINT_DEPLOY_FILES:
        f = ckpt_proj / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f'# {rel}\n', encoding='utf-8')
    for db_name in ('market.db', 'user_data.db'):
        with sqlite3.connect(ckpt_proj / 'data' / db_name) as c:
            c.execute('CREATE TABLE t(x INT)')
            c.execute('INSERT INTO t VALUES (1)')
            c.commit()
    older_ckpts = [
        _touch(ckpt_backups, f'before-tdx-2026112{i}T000000Z-00000{i}', f'ckpt_r25_{i}'.encode(), complete=True)
        for i in (1, 2, 3)
    ]
    for p in older_ckpts:
        real_seal(p)
    older_ckpt_names = {p.name for p in older_ckpts}

    monkeypatch.setattr(
        save_deployment_checkpoint.subprocess,
        'check_output',
        lambda cmd, **kw: (
            'deadbeef' if cmd[:2] == ['git', 'rev-parse']
            else (b'' if cmd[:2] == ['git', 'diff']
                  else json.dumps([{'Image': 'sha256:test'}]))
        ),
    )
    monkeypatch.setattr(save_deployment_checkpoint.subprocess, 'run', lambda *a, **k: None)

    w_root = tmp_path / 'r25_worker_proj'
    w_data = w_root / 'data'
    w_data.mkdir(parents=True)
    w_backups = tmp_path / 'r25_worker_backups'
    w_backups.mkdir(parents=True)
    for db_name in ('market.db', 'user_data.db'):
        with sqlite3.connect(w_data / db_name) as c:
            c.execute('CREATE TABLE t(x INT)')
            c.execute('INSERT INTO t VALUES (1)')
            c.commit()
    older_daily = _touch(w_backups, 'data-center-20261130T000000', b'r25_older_daily', complete=True)
    real_seal(older_daily)

    class _FrozenWorkerDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 30, 12, 0, 0, tzinfo=tz)

    # 1a. Checkpoint: mutate user_data.db DURING commit parent fsync after rename to .evict-committed-*
    ckpt_fsync_mutated = [False]

    def _mutate_ckpt_during_commit_fsync(d):
        res = real_fsync_dir(d)
        if (
            not ckpt_fsync_mutated[0]
            and Path(d).resolve() == ckpt_backups.resolve()
            and any(e.name.startswith('.evict-committed-') for e in ckpt_backups.iterdir())
        ):
            candidates = sorted(
                p for p in ckpt_backups.iterdir()
                if p.is_dir() and p.name.startswith('before-tdx-') and p.name not in older_ckpt_names
            )
            if candidates:
                ckpt_fsync_mutated[0] = True
                _force_chmod_flip_same_mtime(candidates[-1] / 'user_data.db')
        return res

    with monkeypatch.context() as mp:
        mp.setattr(save_deployment_checkpoint, 'ROOT', ckpt_proj)
        mp.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', ckpt_backups)
        mp.setattr(backup_store, 'BACKUP_ROOT', ckpt_backups)
        mp.setattr(backup_store, '_fsync_dir_path', _mutate_ckpt_during_commit_fsync)
        with pytest.raises(RuntimeError, match='modified during verification/commit'):
            save_deployment_checkpoint.main()
    assert ckpt_fsync_mutated[0] is True
    assert not [e for e in ckpt_backups.iterdir() if e.name.startswith('.evict-')]
    for old_p in older_ckpts:
        assert old_p.is_dir() and real_inspect(old_p, verify_hash=True) == 'complete'

    # 1b. Worker ensure_backup(): mutate user_data.db DURING commit parent fsync after rename to .evict-committed-*
    worker_fsync_mutated = [False]

    def _mutate_worker_during_commit_fsync(d):
        res = real_fsync_dir(d)
        if (
            not worker_fsync_mutated[0]
            and Path(d).resolve() == w_backups.resolve()
            and any(e.name.startswith('.evict-committed-') for e in w_backups.iterdir())
        ):
            candidates = sorted(
                p for p in w_backups.iterdir()
                if p.is_dir() and p.name.startswith('data-center-') and p.name != older_daily.name
            )
            if candidates:
                worker_fsync_mutated[0] = True
                _force_chmod_flip_same_mtime(candidates[-1] / 'user_data.db')
        return res

    marker = w_data / 'data_center' / 'prepublication-backup.json'
    with monkeypatch.context() as mp:
        mp.setattr(data_center_worker, 'ROOT', w_root)
        mp.setattr(backup_store, 'BACKUP_ROOT', w_backups)
        mp.setattr(data_center_worker, 'datetime', _FrozenWorkerDatetime)
        mp.setattr(backup_store, '_fsync_dir_path', _mutate_worker_during_commit_fsync)
        with pytest.raises(RuntimeError, match='modified during verification/commit'):
            data_center_worker.ensure_backup('2026-11-30')
    assert worker_fsync_mutated[0] is True
    assert not marker.exists(), 'prepublication-backup.json must NOT be written after commit-fsync tamper'
    assert not [e for e in w_backups.iterdir() if e.name.startswith('.evict-')]
    assert older_daily.is_dir() and real_inspect(older_daily, verify_hash=True) == 'complete'

    # 2. scandir(deploy/) EIO during _TreeMutationWatcher.__enter__ AND during _seal_tree_readonly aborts & rolls back 3/3
    watcher_eio_hit = [False]
    in_watcher = [False]
    real_watcher_enter = backup_store._TreeMutationWatcher.__enter__

    def _tracked_watcher_enter(self_w):
        in_watcher[0] = True
        try:
            return real_watcher_enter(self_w)
        finally:
            in_watcher[0] = False

    def _scandir_eio_in_watcher(path='.'):
        if in_watcher[0] and isinstance(path, (str, os.PathLike)):
            p = Path(path)
            if p.name == 'deploy' and p.parent.parent == ckpt_backups:
                watcher_eio_hit[0] = True
                raise OSError(errno.EIO, 'simulated scandir EIO on deploy/')
        return real_scandir(path)

    with monkeypatch.context() as mp:
        mp.setattr(save_deployment_checkpoint, 'ROOT', ckpt_proj)
        mp.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', ckpt_backups)
        mp.setattr(backup_store, 'BACKUP_ROOT', ckpt_backups)
        mp.setattr(backup_store._TreeMutationWatcher, '__enter__', _tracked_watcher_enter)
        mp.setattr(os, 'scandir', _scandir_eio_in_watcher)
        with pytest.raises(RuntimeError, match='Failed to enumerate backup tree while watching'):
            save_deployment_checkpoint.main()
    assert watcher_eio_hit[0] is True
    assert not [e for e in ckpt_backups.iterdir() if e.name.startswith('.evict-')]
    for old_p in older_ckpts:
        assert old_p.is_dir() and real_inspect(old_p, verify_hash=True) == 'complete'

    seal_eio_hit = [False]
    in_seal = [False]

    def _tracked_seal(path):
        in_seal[0] = True
        try:
            return real_seal(path)
        finally:
            in_seal[0] = False

    def _scandir_eio_in_seal(path='.'):
        if in_seal[0] and isinstance(path, (str, os.PathLike)):
            p = Path(path)
            if p.name == 'deploy' and p.parent.parent == ckpt_backups:
                seal_eio_hit[0] = True
                raise OSError(errno.EIO, 'simulated scandir EIO during seal')
        return real_scandir(path)

    with monkeypatch.context() as mp:
        mp.setattr(save_deployment_checkpoint, 'ROOT', ckpt_proj)
        mp.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', ckpt_backups)
        mp.setattr(backup_store, 'BACKUP_ROOT', ckpt_backups)
        mp.setattr(backup_store, '_seal_tree_readonly', _tracked_seal)
        mp.setattr(os, 'scandir', _scandir_eio_in_seal)
        with pytest.raises(RuntimeError, match='Failed to enumerate backup tree while sealing'):
            save_deployment_checkpoint.main()
    assert seal_eio_hit[0] is True
    assert not [e for e in ckpt_backups.iterdir() if e.name.startswith('.evict-')]
    for old_p in older_ckpts:
        assert old_p.is_dir() and real_inspect(old_p, verify_hash=True) == 'complete'

    # 3. .backup.lock symlink rejected across lock open, ctime tick probe, worker, checkpoint, and mid-lock symlink swap
    ext_target = tmp_path / 'external_lock_target'
    ext_target.write_text('external\n', encoding='utf-8')
    sym_root = tmp_path / 'r25_symlink_backups'
    sym_root.mkdir()
    sym_daily = _touch(sym_root, 'data-center-20261130T000000', b'keep_me_symlink', complete=True)
    real_seal(sym_daily)
    (sym_root / '.backup.lock').symlink_to(ext_target)

    with pytest.raises(RuntimeError, match='symlink'):
        with backup_store.backup_root_lock(sym_root):
            pass
    with pytest.raises(RuntimeError):
        backup_store._wait_for_fs_ctime_tick(sym_root, 1, timeout_s=0.01)

    with monkeypatch.context() as mp:
        mp.setattr(data_center_worker, 'ROOT', w_root)
        mp.setattr(backup_store, 'BACKUP_ROOT', sym_root)
        mp.setattr(data_center_worker, 'datetime', _FrozenWorkerDatetime)
        with pytest.raises(RuntimeError, match='symlink'):
            data_center_worker.backup()
    assert sym_daily.is_dir() and real_inspect(sym_daily, verify_hash=True) == 'complete'

    with monkeypatch.context() as mp:
        mp.setattr(save_deployment_checkpoint, 'ROOT', ckpt_proj)
        mp.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', sym_root)
        mp.setattr(backup_store, 'BACKUP_ROOT', sym_root)
        with pytest.raises(RuntimeError, match='symlink'):
            save_deployment_checkpoint.main()
    assert sym_daily.is_dir() and real_inspect(sym_daily, verify_hash=True) == 'complete'

    # Mid-lock symlink swap after lock acquisition is also rejected by _wait_for_fs_ctime_tick
    swap_root = tmp_path / 'r25_swap_lock'
    swap_root.mkdir()
    with backup_store.backup_root_lock(swap_root):
        lock_file = swap_root / '.backup.lock'
        lock_file.unlink()
        lock_file.symlink_to(ext_target)
        with pytest.raises(RuntimeError, match='symlink/device mismatch'):
            backup_store._wait_for_fs_ctime_tick(swap_root, 1, timeout_s=0.01)

    # 4. EIO on first manifest.json unlink after commit fsync preserves recursive readonly seal upon recovery
    r_unlink = tmp_path / 'r25_unlink_eio'
    r_unlink.mkdir()
    u1 = _touch(r_unlink, 'data-center-20261101T000000', b'unlink_eio_1', complete=True)
    u2 = _touch(r_unlink, 'data-center-20261102T000000', b'unlink_eio_2', complete=True)
    real_seal(u1)
    real_seal(u2)
    unlink_eio_hit = [False]

    def _eio_on_first_manifest_unlink(self_p, missing_ok=False):
        if (
            not unlink_eio_hit[0]
            and self_p.name == 'manifest.json'
            and self_p.parent.parent.name.startswith('.evict-committed-')
            and self_p.parent.parent.parent.resolve() == r_unlink.resolve()
        ):
            unlink_eio_hit[0] = True
            raise OSError(errno.EIO, 'simulated manifest.json unlink EIO')
        return real_unlink(self_p, missing_ok=missing_ok)

    with backup_store.staged_eviction_scope(r_unlink) as tx_u:
        assert tx_u.stage(u1)
        assert tx_u.stage(u2)
        with monkeypatch.context() as mp:
            mp.setattr(Path, 'unlink', _eio_on_first_manifest_unlink)
            with pytest.raises(OSError) as err:
                tx_u.commit()
        assert err.value.errno == errno.EIO
        assert tx_u.committed is True
    assert unlink_eio_hit[0] is True

    restored_u = backup_store.recover_staged_evictions(r_unlink)
    assert u1.name in restored_u and u2.name in restored_u
    assert not [e for e in r_unlink.iterdir() if e.name.startswith('.evict-')]
    for u_item in (u1, u2):
        assert u_item.is_dir() and real_inspect(u_item, verify_hash=True) == 'complete'
        _assert_tree_sealed(u_item)


def test_r26_p1_atomic_commit_boundary_seal_before_restore_and_fifo_nonblock(tmp_path, monkeypatch, capsys):
    """R26/R27: (1) commit point decides publication result — post-rmtree final fsync EIO or post-commit event never rejects already-committed checkpoint/worker; (2) recover_staged_evictions seals inside .evict-committed-* before moving AND rolls back move if post-rename chmod(0o500) hits EIO; (3) writerless FIFO at .backup.lock is rejected inside a real timeout-enforced subprocess."""
    import errno
    import os
    import pytest
    import sqlite3
    import subprocess
    from operations import backup_store, data_center_worker, save_deployment_checkpoint

    real_inspect = backup_store._inspect_backup_state
    real_seal = backup_store._seal_tree_readonly
    real_scandir = os.scandir
    real_chmod = os.chmod
    real_fsync_dir = backup_store._fsync_dir_path
    real_path_lstat = Path.lstat

    def _assert_tree_sealed(root_dir: Path) -> None:
        assert (root_dir.lstat().st_mode & 0o222) == 0
        for desc in root_dir.rglob('*'):
            assert (desc.lstat().st_mode & 0o222) == 0

    def _force_chmod_flip_same_mtime(target: Path) -> None:
        orig_st = real_path_lstat(target)
        real_chmod(target, 0o644)
        raw = bytearray(target.read_bytes())
        raw[0] ^= 0xFF
        target.write_bytes(bytes(raw))
        os.utime(target, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        real_chmod(target, 0o444)

    # 1a. Seal-before-restore: scandir EIO during _seal_tree_readonly keeps writable backup in .evict-committed-* so retry seals & restores it
    r_retry = tmp_path / 'r26_seal_retry'
    r_retry.mkdir()
    ev_dir = r_retry / '.evict-committed-99999-1'
    ev_dir.mkdir()
    b_writable = _touch(ev_dir, 'data-center-20261105T000000', b'writable_hist', complete=True)
    real_chmod(b_writable, 0o700)
    real_chmod(b_writable / 'user_data.db', 0o600)

    eio_fired = [False]
    in_seal = [False]

    def _tracked_seal(path):
        in_seal[0] = True
        try:
            return real_seal(path)
        finally:
            in_seal[0] = False

    def _scandir_eio_on_seal(path='.'):
        if in_seal[0] and isinstance(path, (str, os.PathLike)) and Path(path).name == b_writable.name:
            eio_fired[0] = True
            raise OSError(errno.EIO, 'simulated scandir EIO during recovery seal')
        return real_scandir(path)

    with monkeypatch.context() as mp:
        mp.setattr(backup_store, '_seal_tree_readonly', _tracked_seal)
        mp.setattr(os, 'scandir', _scandir_eio_on_seal)
        with pytest.raises(RuntimeError, match='Failed to enumerate backup tree while sealing'):
            backup_store.recover_staged_evictions(r_retry)
    assert eio_fired[0] is True
    assert b_writable.is_dir()
    assert not (r_retry / b_writable.name).exists()

    # 1b. Post-rename chmod(dest, 0o500) EIO during recovery must abort, move dest back to staging, and succeed cleanly on retry
    chmod_eio_fired = [False]

    def _chmod_eio_on_dest(path, mode, *a, **kw):
        p = Path(path) if isinstance(path, (str, os.PathLike)) else None
        if (
            not chmod_eio_fired[0]
            and p is not None
            and p == (r_retry / b_writable.name)
            and (mode & 0o777) == 0o500
        ):
            chmod_eio_fired[0] = True
            raise OSError(errno.EIO, 'simulated post-rename chmod EIO')
        return real_chmod(path, mode, *a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(backup_store.os, 'chmod', _chmod_eio_on_dest)
        with pytest.raises(OSError) as err:
            backup_store.recover_staged_evictions(r_retry)
    assert err.value.errno == errno.EIO
    assert chmod_eio_fired[0] is True
    assert ev_dir.is_dir() and b_writable.is_dir()
    assert not (r_retry / b_writable.name).exists()

    # Retry after fault clears seals recursively and restores to root with 0o500 top-level mode
    restored = backup_store.recover_staged_evictions(r_retry)
    assert b_writable.name in restored
    dest = r_retry / b_writable.name
    assert dest.is_dir() and real_inspect(dest, verify_hash=True) == 'complete'
    _assert_tree_sealed(dest)
    assert not [e for e in r_retry.iterdir() if e.name.startswith('.evict-')]

    # 2. Writerless FIFO at .backup.lock rejected immediately inside a real timeout-enforced subprocess (cannot hang)
    fifo_root = tmp_path / 'r26_fifo_lock'
    fifo_root.mkdir()
    os.mkfifo(fifo_root / '.backup.lock')
    repo_root = str(Path(__file__).resolve().parents[1])
    probe_script = (
        f"import pathlib, sys; sys.path.insert(0, {repo_root!r}); "
        "from operations import backup_store; "
        f"root = pathlib.Path({str(fifo_root)!r}); "
        "ok1 = ok2 = False\n"
        "try:\n"
        "    backup_store._wait_for_fs_ctime_tick(root, 1, timeout_s=0.05)\n"
        "except RuntimeError:\n"
        "    ok1 = True\n"
        "try:\n"
        "    with backup_store.backup_root_lock(root):\n"
        "        pass\n"
        "except RuntimeError:\n"
        "    ok2 = True\n"
        "assert ok1 and ok2, (ok1, ok2)\n"
    )
    proc = subprocess.run([sys.executable, '-c', probe_script], timeout=5, capture_output=True, text=True)
    assert proc.returncode == 0, f'FIFO subprocess failed: {proc.stderr}'

    # 3. Atomic commit boundary on BOTH checkpoint & worker:
    #    (a) EIO on post-rmtree final root fsync still completes publication cleanly (new backup healthy, old evicted)
    #    (b) Post-rmtree event during final root fsync does not trigger false post-commit rejection
    ckpt_proj = tmp_path / 'r26_ckpt_proj'
    (ckpt_proj / 'data').mkdir(parents=True)
    (ckpt_proj / 'web' / 'backend').mkdir(parents=True)
    (ckpt_proj / 'web' / 'frontend').mkdir(parents=True)
    for rel in backup_store.REQUIRED_CHECKPOINT_DEPLOY_FILES:
        f = ckpt_proj / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f'# {rel}\n', encoding='utf-8')
    for db_name in ('market.db', 'user_data.db'):
        with sqlite3.connect(ckpt_proj / 'data' / db_name) as c:
            c.execute('CREATE TABLE t(x INT)')
            c.execute('INSERT INTO t VALUES (1)')
            c.commit()

    def _run_ckpt_post_rmtree_case(mode: str):
        b_dir = tmp_path / f'r26_ckpt_{mode}'
        b_dir.mkdir()
        seeded = [
            _touch(b_dir, f'before-tdx-2026112{i}T000000Z-00000{i}', f'r26_{mode}_{i}'.encode(), complete=True)
            for i in (1, 2, 3)
        ]
        for s in seeded:
            real_seal(s)
        seeded_names = {s.name for s in seeded}
        saw_committed = [False]
        fired = [False]

        def _hook_fsync(d):
            if Path(d).resolve() == b_dir.resolve():
                has_comm = any(e.name.startswith('.evict-committed-') for e in b_dir.iterdir())
                if has_comm:
                    saw_committed[0] = True
                elif saw_committed[0] and not fired[0]:
                    fired[0] = True
                    if mode == 'eio':
                        raise OSError(errno.EIO, 'simulated post-rmtree final fsync EIO')
                    cands = sorted(
                        p for p in b_dir.iterdir()
                        if p.is_dir() and p.name.startswith('before-tdx-') and p.name not in seeded_names
                    )
                    if cands:
                        _force_chmod_flip_same_mtime(cands[-1] / 'user_data.db')
            return real_fsync_dir(d)

        capsys.readouterr()
        with monkeypatch.context() as mp:
            mp.setattr(save_deployment_checkpoint, 'ROOT', ckpt_proj)
            mp.setattr(save_deployment_checkpoint, 'BACKUP_ROOT', b_dir)
            mp.setattr(backup_store, 'BACKUP_ROOT', b_dir)
            mp.setattr(backup_store, '_fsync_dir_path', _hook_fsync)
            mp.setattr(
                save_deployment_checkpoint.subprocess,
                'check_output',
                lambda cmd, **kw: (
                    'deadbeef' if cmd[:2] == ['git', 'rev-parse']
                    else (b'' if cmd[:2] == ['git', 'diff']
                          else json.dumps([{'Image': 'sha256:test'}]))
                ),
            )
            mp.setattr(save_deployment_checkpoint.subprocess, 'run', lambda *a, **k: None)
            save_deployment_checkpoint.main()
        out_lines = [ln.strip() for ln in capsys.readouterr().out.splitlines() if ln.strip()]
        assert fired[0] is True
        assert out_lines and Path(out_lines[-1]).parent == b_dir
        assert not [e for e in b_dir.iterdir() if e.name.startswith('.evict-')]
        kept = sorted(p for p in b_dir.iterdir() if p.is_dir() and p.name.startswith('before-tdx-'))
        assert len(kept) == 3 and seeded[0].name not in {p.name for p in kept}
        if mode == 'eio':
            for kp in kept:
                assert real_inspect(kp, verify_hash=True) == 'complete'
                _assert_tree_sealed(kp)

    _run_ckpt_post_rmtree_case('eio')
    _run_ckpt_post_rmtree_case('post_event')

    class _FrozenWorkerDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 30, 12, 0, 0, tzinfo=tz)

    def _run_worker_post_rmtree_case(mode: str):
        w_root = tmp_path / f'r26_worker_proj_{mode}'
        w_data = w_root / 'data'
        w_data.mkdir(parents=True)
        for db_name in ('market.db', 'user_data.db'):
            with sqlite3.connect(w_data / db_name) as c:
                c.execute('CREATE TABLE t(x INT)')
                c.execute('INSERT INTO t VALUES (1)')
                c.commit()
        w_dir = tmp_path / f'r26_worker_backups_{mode}'
        w_dir.mkdir()
        older = _touch(w_dir, 'data-center-20261130T000000', f'r26_w_{mode}'.encode(), complete=True)
        real_seal(older)
        saw_committed = [False]
        fired = [False]

        def _hook_fsync(d):
            if Path(d).resolve() == w_dir.resolve():
                has_comm = any(e.name.startswith('.evict-committed-') for e in w_dir.iterdir())
                if has_comm:
                    saw_committed[0] = True
                elif saw_committed[0] and not fired[0]:
                    fired[0] = True
                    if mode == 'eio':
                        raise OSError(errno.EIO, 'simulated worker post-rmtree final fsync EIO')
                    cands = sorted(
                        p for p in w_dir.iterdir()
                        if p.is_dir() and p.name.startswith('data-center-') and p.name != older.name
                    )
                    if cands:
                        _force_chmod_flip_same_mtime(cands[-1] / 'user_data.db')
            return real_fsync_dir(d)

        with monkeypatch.context() as mp:
            mp.setattr(data_center_worker, 'ROOT', w_root)
            mp.setattr(backup_store, 'BACKUP_ROOT', w_dir)
            mp.setattr(data_center_worker, 'datetime', _FrozenWorkerDatetime)
            mp.setattr(backup_store, '_fsync_dir_path', _hook_fsync)
            data_center_worker.ensure_backup('2026-11-30')
        assert fired[0] is True
        marker = w_data / 'data_center' / 'prepublication-backup.json'
        assert marker.is_file()
        meta = json.loads(marker.read_text(encoding='utf-8'))
        published = Path(meta['result']['directory'])
        assert published.is_dir() and published.parent == w_dir and published != older
        assert not older.exists()
        assert not [e for e in w_dir.iterdir() if e.name.startswith('.evict-')]
        if mode == 'eio':
            assert real_inspect(published, verify_hash=True) == 'complete'
            _assert_tree_sealed(published)

    _run_worker_post_rmtree_case('eio')
    _run_worker_post_rmtree_case('post_event')
