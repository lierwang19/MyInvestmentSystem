"""投资系统备份写在致态 4T，并按交易日、周备和体积上限清理。"""
from contextlib import contextmanager, nullcontext
import ctypes
from datetime import datetime, timedelta
import errno
import os
from pathlib import Path
import sys
_BACKUP_CODE_ROOT = str(Path(__file__).resolve().parents[1])
if _BACKUP_CODE_ROOT not in sys.path:
    sys.path.insert(0, _BACKUP_CODE_ROOT)
try:
    import fcntl
except ImportError:
    from web.backend import file_lock as fcntl
import hashlib
import json
import logging
import re
import shutil
import stat
import threading
import time
from typing import Optional
from zoneinfo import ZoneInfo

BACKUP_ROOT = Path(os.environ.get('DATA_CENTER_BACKUP_ROOT') or '/data/backup/myinvestmentsystem/data-center')
MIN_FREE = 40 * 1024 ** 3
MAX_BYTES = 250 * 1024 ** 3
DAILY_KEEP = 10
WEEKLY_KEEP = 8
CHECKPOINT_KEEP = 3
SHANGHAI = ZoneInfo('Asia/Shanghai')
REQUIRED_DBS = ('market.db', 'user_data.db')
REQUIRED_CHECKPOINT_DEPLOY_FILES = (
    'compose.workstation.yml',
    'web/backend/Dockerfile.workstation',
    'web/frontend/Dockerfile.workstation',
    'web/frontend/nginx.workstation.conf',
    'web/backend/requirements.workstation.lock.txt',
)
REQUIRED_CHECKPOINT_FILES = (
    'tracked-working-tree.patch',
    'rollback.compose.json',
    *(f'deploy/{rel}' for rel in REQUIRED_CHECKPOINT_DEPLOY_FILES),
)
CHECKPOINT_MANIFEST_VERSION = 2
_LEGACY_CHECKPOINT_MANIFEST_KEYS = {'created_at', 'root', 'git_commit', 'databases', 'images'}
_V2_CHECKPOINT_MARKERS = ('manifest_version', 'files', 'status', 'publish_seq', 'checkpoint_id')
_LEGACY_BY_KEY_RE = re.compile(r'\A(?:before-[a-z0-9-]+|data-center):[0-9]{8}T[0-9]{6}Z?\Z')
_DIR_SEQ_KEY_RE = re.compile(r'\A(?:before-[a-z0-9-]+|data-center)-[0-9]{8}T[0-9]{6}Z?(?:-(?P<seq>[0-9]+))?\Z')

_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_LOCK_STATE = threading.local()
_EVICT_TX_STATE = threading.local()
_LOGGER = logging.getLogger(__name__)


class BackupSpaceError(RuntimeError):
    pass


def _thread_lock_for(key: str) -> threading.RLock:
    with _LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def backup_root_lock(root=None):
    """跨线程且跨进程的可重入备份目录独占锁（防止日备与检查点并发 prune 竞态）。"""
    root_path = BACKUP_ROOT if root is None else Path(root)
    root_path.mkdir(parents=True, exist_ok=True)
    key = os.path.realpath(str(root_path))
    rlock = _thread_lock_for(key)
    rlock.acquire()
    depths = getattr(_LOCK_STATE, 'depths', None)
    if depths is None:
        depths = {}
        _LOCK_STATE.depths = depths
    files = getattr(_LOCK_STATE, 'files', None)
    if files is None:
        files = {}
        _LOCK_STATE.files = files
    depth = depths.get(key, 0)
    try:
        if depth == 0:
            lock_path = root_path / '.backup.lock'
            open_flags = (
                os.O_RDWR
                | os.O_CREAT
                | getattr(os, 'O_NOFOLLOW', 0)
                | getattr(os, 'O_CLOEXEC', 0)
                | getattr(os, 'O_NONBLOCK', 0)
            )
            try:
                lock_fd = os.open(str(lock_path), open_flags, 0o600)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise RuntimeError(f'Backup lock path must not be a symlink: {lock_path}') from exc
                raise
            fd_owned = True
            lock_file = None
            try:
                fst = os.fstat(lock_fd)
                lst = os.lstat(lock_path)
                rst = os.stat(root_path)
                if (
                    stat.S_ISLNK(lst.st_mode)
                    or not stat.S_ISREG(lst.st_mode)
                    or not stat.S_ISREG(fst.st_mode)
                    or fst.st_dev != rst.st_dev
                    or fst.st_dev != lst.st_dev
                    or fst.st_ino != lst.st_ino
                ):
                    raise RuntimeError(f'Invalid backup lock file (symlink/device mismatch): {lock_path}')
                lock_file = os.fdopen(lock_fd, 'a+', encoding='utf-8')
                fd_owned = False
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            except Exception:
                if fd_owned:
                    os.close(lock_fd)
                elif lock_file is not None:
                    lock_file.close()
                raise
            files[key] = lock_file
        depths[key] = depth + 1
        yield root_path
    finally:
        new_depth = depths.get(key, 1) - 1
        if new_depth <= 0:
            depths.pop(key, None)
            lock_file = files.pop(key, None)
            if lock_file is not None:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_file.close()
        else:
            depths[key] = new_depth
        rlock.release()


def _fsync_file_path(file_path: Path) -> None:
    if sys.platform == "win32":
        try:
            fd = os.open(str(file_path), os.O_RDWR | getattr(os, "O_BINARY", 0))
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)
        return
    fd = os.open(str(file_path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir_path(dir_path: Path) -> None:
    if sys.platform == "win32":
        return
    fd = os.open(str(dir_path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_tree_bottom_up(root_dir: Path) -> None:
    """自底向上持久化整棵目录树：显式调用 entry.stat(follow_symlinks=False) 分类并绝不吞掉 ENOENT/EIO，一旦失败立即中止发布。"""
    def _walk(current: Path) -> None:
        subdirs: list[Path] = []
        files: list[Path] = []
        with os.scandir(str(current)) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            st = entry.stat(follow_symlinks=False)
            mode = st.st_mode
            if stat.S_ISLNK(mode):
                continue
            if stat.S_ISDIR(mode):
                subdirs.append(Path(entry.path))
            elif stat.S_ISREG(mode):
                files.append(Path(entry.path))
            else:
                raise OSError(f'Unexpected non-regular staging entry: {entry.path}')
        for subdir in subdirs:
            _walk(subdir)
        for fpath in files:
            _fsync_file_path(fpath)
        _fsync_dir_path(current)

    _walk(Path(root_dir))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _is_valid_sha256_hex(value) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in '0123456789abcdef' for ch in value.lower())
    )


def _valid_legacy_by_key_item(key, val) -> bool:
    return (
        isinstance(key, str)
        and bool(_LEGACY_BY_KEY_RE.fullmatch(key))
        and isinstance(val, int)
        and not isinstance(val, bool)
        and val >= 0
    )


def _valid_dir_seq_item(key, val) -> bool:
    if (
        not isinstance(key, str)
        or isinstance(val, bool)
        or not isinstance(val, int)
        or val < 1
    ):
        return False
    m = _DIR_SEQ_KEY_RE.fullmatch(key)
    if m is None:
        return False
    seq_str = m.group('seq')
    if seq_str is not None and seq_str != f'{val:06d}':
        return False
    return True


def _strict_json_loads(raw_text: str):
    """严格解析 JSON：拒绝任何重复键，防止同键覆盖篡改序号高水位。"""
    def _no_dup_pairs(pairs):
        obj = {}
        for k, v in pairs:
            if k in obj:
                raise ValueError(f'Duplicate JSON key: {k!r}')
            obj[k] = v
        return obj

    return json.loads(raw_text, object_pairs_hook=_no_dup_pairs)


def _atomic_write_json(path: Path, payload: dict) -> None:
    tmp_path = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    try:
        with tmp_path.open('w', encoding='utf-8') as stream:
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
        _fsync_dir_path(path.parent)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _read_seq_ledger(seq_file: Path, *, strict: bool = False) -> dict:
    """读取单调序号账本：
    1) 仅当账本不存在 (FileNotFoundError) 时按 0 初始化；
    2) 拒绝任何重复 JSON 键及未知结构；
    3) 已有账本含 global_seq 时要求为 >= 1 且 >= max(dir_seq.values()) 的整数（排除 bool）；
    4) 已有账本缺失 global_seq 时，仅允许纯 pre-R7 旧结构（精确键 {'by_key'}、非空、键格式匹配且全为非负整数），
       否则一律视为损坏并在 strict=True 时 fail-closed 保留原件中止。
    """
    default = {'global_seq': 0, 'by_key': {}, 'dir_seq': {}}
    try:
        raw_seq = seq_file.read_text(encoding='utf-8')
    except FileNotFoundError:
        return default
    except UnicodeDecodeError as exc:
        if strict:
            raise RuntimeError(f'Backup sequence ledger corrupted: {seq_file}') from exc
        return default
    except OSError:
        if strict:
            raise
        return default

    try:
        loaded = _strict_json_loads(raw_seq)
    except (TypeError, ValueError) as exc:
        if strict:
            raise RuntimeError(f'Backup sequence ledger corrupted: {seq_file}') from exc
        return default
    if not isinstance(loaded, dict):
        if strict:
            raise RuntimeError(f'Backup sequence ledger invalid structure: {seq_file}')
        return default

    allowed_keys = {'global_seq', 'by_key', 'dir_seq'}
    if not set(loaded.keys()).issubset(allowed_keys):
        if strict:
            raise RuntimeError(f'Backup sequence ledger unexpected keys: {seq_file}')
        return default

    by_key_raw = loaded.get('by_key')
    if 'by_key' in loaded and not isinstance(by_key_raw, dict):
        if strict:
            raise RuntimeError(f'Backup sequence ledger invalid by_key: {seq_file}')
        return default

    if 'global_seq' in loaded:
        # 现行账本：必须精确携带 {'global_seq', 'by_key', 'dir_seq'}，且所有 dir_seq 与可选过渡 by_key 均须为已知合法键值及一致高水位。
        if set(loaded.keys()) != allowed_keys:
            if strict:
                raise RuntimeError(f'Backup sequence ledger incomplete current schema: {seq_file}')
            return default
        g_raw = loaded.get('global_seq')
        if not isinstance(g_raw, int) or isinstance(g_raw, bool) or g_raw < 1:
            if strict:
                raise RuntimeError(f'Backup sequence ledger invalid global_seq: {seq_file}')
            return default
        d_raw = loaded.get('dir_seq')
        if (
            not isinstance(d_raw, dict)
            or not all(_valid_dir_seq_item(k, v) and v <= g_raw for k, v in d_raw.items())
            or len(set(d_raw.values())) != len(d_raw)
        ):
            if strict:
                raise RuntimeError(f'Backup sequence ledger invalid dir_seq: {seq_file}')
            return default
        if not isinstance(by_key_raw, dict):
            if strict:
                raise RuntimeError(f'Backup sequence ledger invalid by_key: {seq_file}')
            return default
        if by_key_raw:
            if not d_raw or not all(
                _valid_legacy_by_key_item(k, v) and v + 1 <= g_raw
                for k, v in by_key_raw.items()
            ):
                if strict:
                    raise RuntimeError(f'Backup sequence ledger invalid by_key: {seq_file}')
                return default
        return {
            'global_seq': g_raw,
            'by_key': {},
            'dir_seq': dict(d_raw),
        }

    # 已有账本缺失 global_seq：严格仅认可纯 pre-R7 格式（仅有 by_key 且全为标准 timestamp 键 + 非负整数）
    is_valid_legacy = (
        set(loaded.keys()) == {'by_key'}
        and isinstance(by_key_raw, dict)
        and len(by_key_raw) > 0
        and all(_valid_legacy_by_key_item(k, v) for k, v in by_key_raw.items())
    )
    if not is_valid_legacy:
        if strict:
            raise RuntimeError(f'Backup sequence ledger missing trustworthy high-water mark: {seq_file}')
        return default

    migrated_floor = max(v + 1 for v in by_key_raw.values())
    return {
        'global_seq': migrated_floor,
        'by_key': dict(by_key_raw),
        'dir_seq': {},
    }


def get_publish_seq(root=None, folder_name: str = ''):
    """查询指定目录在序号账本中记录的持久化单调发布序号。"""
    if not folder_name:
        return None
    root_path = BACKUP_ROOT if root is None else Path(root)
    ledger = _read_seq_ledger(root_path / '.backup-seq.json', strict=False)
    val = ledger.get('dir_seq', {}).get(folder_name)
    return val if (isinstance(val, int) and not isinstance(val, bool) and val > 0) else None


def allocate_backup_dir(root=None, prefix: str = '', stamp: str = '') -> Path:
    """在共用目录锁内单调分配全局唯一的备份/检查点目录（{prefix}-{stamp}-{global_seq:06d}，账本不可读时 fail-closed，绝不因淘汰复用 ID/Tag）。"""
    root_path = BACKUP_ROOT if root is None else Path(root)
    with backup_root_lock(root_path):
        seq_file = root_path / '.backup-seq.json'
        seq_data = _read_seq_ledger(seq_file, strict=True)

        dir_seq = seq_data['dir_seq']
        max_dir_seq = max(
            (v for v in dir_seq.values() if isinstance(v, int) and not isinstance(v, bool) and v >= 0),
            default=0,
        )

        base_name = f'{prefix}-{stamp}'
        disk_max_seq = 0
        for entry in root_path.iterdir():
            ename = entry.name
            if ename.startswith('.'):
                continue
            m_disk = _DIR_SEQ_KEY_RE.fullmatch(ename)
            if m_disk and m_disk.group('seq'):
                disk_max_seq = max(disk_max_seq, int(m_disk.group('seq')))
            if ename.startswith(base_name + '-'):
                suffix = ename[len(base_name) + 1:]
                if suffix.isdigit():
                    disk_max_seq = max(disk_max_seq, int(suffix))
            if entry.is_dir() and not entry.is_symlink():
                try:
                    mf = json.loads((entry / 'manifest.json').read_text(encoding='utf-8'))
                    if isinstance(mf, dict):
                        pseq = mf.get('publish_seq')
                        if isinstance(pseq, int) and not isinstance(pseq, bool) and pseq >= 0:
                            disk_max_seq = max(disk_max_seq, pseq)
                except (OSError, TypeError, ValueError):
                    pass

        global_seq = max(int(seq_data.get('global_seq', 0)), max_dir_seq, disk_max_seq) + 1
        candidate = root_path / f'{base_name}-{global_seq:06d}'
        while candidate.exists():
            global_seq += 1
            candidate = root_path / f'{base_name}-{global_seq:06d}'

        dir_seq.pop(candidate.name, None)
        dir_seq[candidate.name] = global_seq
        while len(dir_seq) > 1024:
            oldest_dir = next(iter(dir_seq))
            if oldest_dir != candidate.name:
                dir_seq.pop(oldest_dir, None)
            else:
                break

        _atomic_write_json(seq_file, {'global_seq': global_seq, 'by_key': {}, 'dir_seq': dir_seq})
        return candidate


def _seal_tree_readonly(path: Path) -> int:
    """自底向上把已校验的备份/检查点目录及其文件设为只读（文件 0o444、目录 0o500），防止终检提交期间被静默篡改。"""
    root_st = path.lstat()
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        raise RuntimeError(f'Published backup path is not a regular directory: {path}')
    max_ctime_ns = 0

    def _raise_walk_err(exc: OSError) -> None:
        raise RuntimeError(f'Failed to enumerate backup tree while sealing {path}: {exc}') from exc

    for dirpath, dirnames, filenames in os.walk(path, topdown=False, followlinks=False, onerror=_raise_walk_err):
        cur_dir = Path(dirpath)
        for fname in filenames:
            fpath = cur_dir / fname
            fst = fpath.lstat()
            if stat.S_ISLNK(fst.st_mode) or not stat.S_ISREG(fst.st_mode):
                raise RuntimeError(f'Unsafe non-regular file in backup tree: {fpath}')
            if stat.S_IMODE(fst.st_mode) != 0o444:
                os.chmod(fpath, 0o444)
                fst = os.lstat(fpath)
            max_ctime_ns = max(max_ctime_ns, fst.st_ctime_ns)
        for dname in dirnames:
            dpath = cur_dir / dname
            dst = dpath.lstat()
            if stat.S_ISLNK(dst.st_mode) or not stat.S_ISDIR(dst.st_mode):
                raise RuntimeError(f'Unsafe symlink or non-dir in backup tree: {dpath}')
            if stat.S_IMODE(dst.st_mode) != 0o500:
                os.chmod(dpath, 0o500)
                dst = os.lstat(dpath)
            max_ctime_ns = max(max_ctime_ns, dst.st_ctime_ns)
    if stat.S_IMODE(root_st.st_mode) != 0o500:
        os.chmod(path, 0o500)
        root_st = os.lstat(path)
    max_ctime_ns = max(max_ctime_ns, root_st.st_ctime_ns)
    return max_ctime_ns


def _wait_for_fs_ctime_tick(root: Path, min_ctime_ns: int, timeout_s: float = 0.2) -> None:
    """等待同一文件系统粗糙 inode 时钟严格跨过 min_ctime_ns；超时、符号链接或探测失败一律 fail-closed 拒绝继续提交。"""
    if not isinstance(min_ctime_ns, int) or min_ctime_ns <= 0:
        raise RuntimeError(f'Invalid sealed ctime baseline ({min_ctime_ns}) under {root}')
    deadline = time.monotonic() + max(0.005, float(timeout_s))
    lock_path = root / '.backup.lock'
    files = getattr(_LOCK_STATE, 'files', None)
    lock_file = files.get(os.path.realpath(str(root))) if isinstance(files, dict) else None
    if lock_file is not None:
        try:
            fd = lock_file.fileno()
            fst = os.fstat(fd)
            pst = os.lstat(lock_path)
            rst = os.stat(root)
            if (
                stat.S_ISLNK(pst.st_mode)
                or not stat.S_ISREG(pst.st_mode)
                or not stat.S_ISREG(fst.st_mode)
                or fst.st_dev != rst.st_dev
                or fst.st_dev != pst.st_dev
                or fst.st_ino != pst.st_ino
            ):
                raise RuntimeError(f'Invalid backup lock probe (symlink/device mismatch) under {root}')
            mode = stat.S_IMODE(fst.st_mode)
            while True:
                os.fchmod(fd, mode)
                if os.fstat(fd).st_ctime_ns > min_ctime_ns:
                    return
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.001)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f'Failed to confirm filesystem ctime advance under {root}: {exc}') from exc
        raise RuntimeError(f'Filesystem ctime clock did not advance past sealed ctime ({min_ctime_ns}) under {root}')

    open_flags = (
        os.O_RDONLY
        | getattr(os, 'O_NOFOLLOW', 0)
        | getattr(os, 'O_CLOEXEC', 0)
        | getattr(os, 'O_NONBLOCK', 0)
    )
    probe_fd = -1
    try:
        probe_fd = os.open(str(lock_path), open_flags)
        fst = os.fstat(probe_fd)
        pst = os.lstat(lock_path)
        rst = os.stat(root)
        if (
            stat.S_ISLNK(pst.st_mode)
            or not stat.S_ISREG(pst.st_mode)
            or not stat.S_ISREG(fst.st_mode)
            or fst.st_dev != rst.st_dev
            or fst.st_dev != pst.st_dev
            or fst.st_ino != pst.st_ino
        ):
            raise RuntimeError(f'Invalid backup lock probe (symlink/device mismatch) under {root}')
        mode = stat.S_IMODE(fst.st_mode)
        while True:
            os.fchmod(probe_fd, mode)
            if os.fstat(probe_fd).st_ctime_ns > min_ctime_ns:
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.001)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f'Failed to confirm filesystem ctime advance under {root}: {exc}') from exc
    finally:
        if probe_fd >= 0:
            try:
                os.close(probe_fd)
            except OSError:
                pass
    raise RuntimeError(f'Filesystem ctime clock did not advance past sealed ctime ({min_ctime_ns}) under {root}')


_INOTIFY_MUTATION_MASK = (
    0x00000002  # IN_MODIFY
    | 0x00000004  # IN_ATTRIB
    | 0x00000008  # IN_CLOSE_WRITE
    | 0x00000040  # IN_MOVED_FROM
    | 0x00000080  # IN_MOVED_TO
    | 0x00000100  # IN_CREATE
    | 0x00000200  # IN_DELETE
    | 0x00000400  # IN_DELETE_SELF
    | 0x00000800  # IN_MOVE_SELF
    | 0x02000000  # IN_DONT_FOLLOW
)


def _load_inotify_libc():
    libc = ctypes.CDLL(None, use_errno=True)
    init1 = getattr(libc, 'inotify_init1', None)
    add_watch = getattr(libc, 'inotify_add_watch', None)
    if init1 is None or add_watch is None:
        raise RuntimeError('Linux inotify syscalls unavailable in libc')
    init1.argtypes = [ctypes.c_int]
    init1.restype = ctypes.c_int
    add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    add_watch.restype = ctypes.c_int
    return init1, add_watch


class _TreeMutationWatcher:
    """基于内核 inotify 的只读树零死窗变更监视器，拦截终检全程与提交瞬间任何属性/内容/结构修改。"""

    def __init__(self, root: Path):
        self.root = Path(root)
        self._fd = -1
        self._dirty = False

    def __enter__(self) -> '_TreeMutationWatcher':
        init1, add_watch = _load_inotify_libc()
        flags = getattr(os, 'O_NONBLOCK', 0o4000) | getattr(os, 'O_CLOEXEC', 0o2000000)
        fd = init1(flags)
        if fd < 0:
            err = ctypes.get_errno()
            raise RuntimeError(f'Failed to initialize inotify watcher (errno={err}) for {self.root}')
        self._fd = fd
        try:
            root_st = os.lstat(self.root)
            if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
                raise RuntimeError(f'Published backup path is not a regular directory: {self.root}')
            if add_watch(self._fd, os.fsencode(self.root), _INOTIFY_MUTATION_MASK) < 0:
                err = ctypes.get_errno()
                raise RuntimeError(f'Failed to watch backup root dir (errno={err}): {self.root}')

            def _raise_walk_err(exc: OSError) -> None:
                raise RuntimeError(f'Failed to enumerate backup tree while watching {self.root}: {exc}') from exc

            for dirpath, dirnames, filenames in os.walk(self.root, topdown=True, followlinks=False, onerror=_raise_walk_err):
                cur_dir = Path(dirpath)
                for dname in dirnames:
                    dpath = cur_dir / dname
                    dst = os.lstat(dpath)
                    if stat.S_ISLNK(dst.st_mode) or not stat.S_ISDIR(dst.st_mode):
                        raise RuntimeError(f'Unsafe symlink or non-dir in backup tree: {dpath}')
                    if add_watch(self._fd, os.fsencode(dpath), _INOTIFY_MUTATION_MASK) < 0:
                        err = ctypes.get_errno()
                        raise RuntimeError(f'Failed to watch backup subdir (errno={err}): {dpath}')
                for fname in filenames:
                    fpath = cur_dir / fname
                    fst = os.lstat(fpath)
                    if stat.S_ISLNK(fst.st_mode) or not stat.S_ISREG(fst.st_mode):
                        raise RuntimeError(f'Unsafe non-regular file in backup tree: {fpath}')
                    if add_watch(self._fd, os.fsencode(fpath), _INOTIFY_MUTATION_MASK) < 0:
                        err = ctypes.get_errno()
                        raise RuntimeError(f'Failed to watch backup file (errno={err}): {fpath}')
            return self
        except Exception:
            self.close()
            raise

    def has_events(self) -> bool:
        if self._dirty:
            return True
        if self._fd < 0:
            self._dirty = True
            return True
        while True:
            try:
                data = os.read(self._fd, 4096)
            except InterruptedError:
                continue
            except BlockingIOError:
                return False
            except OSError:
                self._dirty = True
                return True
            if data:
                self._dirty = True
                return True
            return self._dirty

    def assert_clean(self) -> None:
        if self.has_events():
            raise RuntimeError(f'Published backup tree was modified during verification/commit: {self.root}')

    def close(self) -> None:
        fd = self._fd
        self._fd = -1
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


def _make_tree_writable(path: Path) -> None:
    """在清理前自顶向下恢复目录与文件写权限，使此前只读封存的旧备份可顺利删除。"""
    try:
        st = path.lstat()
    except OSError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    for dirpath, dirnames, filenames in os.walk(path, topdown=True, followlinks=False):
        cur_dir = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in dirnames:
            dpath = cur_dir / dname
            try:
                dst = dpath.lstat()
                if stat.S_ISLNK(dst.st_mode) or not stat.S_ISDIR(dst.st_mode):
                    continue
                os.chmod(dpath, 0o700)
                kept_dirs.append(dname)
            except OSError:
                continue
        dirnames[:] = kept_dirs
        for fname in filenames:
            fpath = cur_dir / fname
            try:
                fst = fpath.lstat()
                if not stat.S_ISLNK(fst.st_mode) and stat.S_ISREG(fst.st_mode):
                    os.chmod(fpath, 0o600)
            except OSError:
                continue


def _rename_dir_preserving_mode(src: Path, dst: Path, *, strict_mode_restore: bool = False) -> None:
    """跨父目录重命名只读目录时临时补充写位以允许更新 '..'，结束后恢复原始权限。"""
    try:
        st = src.lstat()
        orig_mode = stat.S_IMODE(st.st_mode)
    except OSError:
        st = None
        orig_mode = None
    need_chmod = (
        orig_mode is not None
        and st is not None
        and not stat.S_ISLNK(st.st_mode)
        and stat.S_ISDIR(st.st_mode)
        and (orig_mode & 0o200) == 0
    )
    if need_chmod:
        os.chmod(src, orig_mode | 0o200)
    moved = False
    try:
        src.rename(dst)
        moved = True
    finally:
        if need_chmod:
            target_after = dst if moved else (src if src.exists() else None)
            if target_after is not None:
                try:
                    os.chmod(target_after, orig_mode)
                except OSError:
                    if strict_mode_restore and moved:
                        try:
                            dst.rename(src)
                        except OSError:
                            pass
                        raise


class _StagedEvictionTx:
    """两阶段可恢复淘汰事务：先原子移入同卷 .evict-* 暂存区，仅在调用方最终内容校验通过并显式 commit 后才物理删除。"""

    def __init__(self, root: Path):
        self.root = root
        self.evict_dir: Optional[Path] = None
        self.staged: list[tuple[Path, Path]] = []
        self.committed = False
        self.post_commit_warnings: list[str] = []

    def _ensure_evict_dir(self) -> Path:
        if self.evict_dir is not None:
            return self.evict_dir
        base = f'.evict-{os.getpid()}-{threading.get_ident()}'
        for idx in range(10000):
            name = base if idx == 0 else f'{base}-{idx}'
            cand = self.root / name
            try:
                cand.mkdir(parents=True, exist_ok=False)
                cand.chmod(0o700)
                _fsync_dir_path(self.root)
                self.evict_dir = cand
                return cand
            except FileExistsError:
                continue
        raise RuntimeError(f'Unable to allocate unique evict staging dir under {self.root}')

    def stage(self, path: Path) -> bool:
        if self.committed:
            raise RuntimeError('Cannot stage eviction on an already committed transaction')
        if not path.exists():
            return False
        evict_dir = self._ensure_evict_dir()
        target = evict_dir / path.name
        try:
            _rename_dir_preserving_mode(path, target)
        except FileNotFoundError:
            return False
        self.staged.append((path, target))
        _fsync_dir_path(evict_dir)
        _fsync_dir_path(self.root)
        return True

    def commit(self, *, pre_commit_check=None, suppress_post_commit_errors: bool = False) -> None:
        if self.committed:
            return
        if pre_commit_check is not None:
            pre_commit_check()
        if self.evict_dir is not None and self.evict_dir.exists():
            prev_evict_dir = self.evict_dir
            prev_staged = list(self.staged)
            base = self.evict_dir.name.replace('.evict-', '.evict-committed-', 1)
            committed_dir = self.root / base
            if committed_dir.exists():
                for idx in range(1, 10000):
                    cand = self.root / f'{base}-{idx}'
                    if not cand.exists():
                        committed_dir = cand
                        break
            self.evict_dir.rename(committed_dir)
            self.evict_dir = committed_dir
            self.staged = [
                (orig_path, committed_dir / orig_path.name)
                for orig_path, _ in self.staged
            ]
            try:
                _fsync_dir_path(self.root)
                if pre_commit_check is not None:
                    pre_commit_check()
            except Exception:
                try:
                    committed_dir.rename(prev_evict_dir)
                    self.evict_dir = prev_evict_dir
                    self.staged = prev_staged
                except OSError:
                    pass
                self.rollback()
                raise
            self.committed = True
            try:
                for child in sorted(committed_dir.iterdir(), key=lambda p: p.name):
                    if child.is_symlink() or not child.is_dir():
                        continue
                    if child.name.startswith('before-') or child.name.startswith('data-center-'):
                        child_st = os.lstat(child)
                        orig_mode = stat.S_IMODE(child_st.st_mode)
                        need_chmod = (orig_mode & 0o200) == 0
                        if need_chmod:
                            os.chmod(child, orig_mode | 0o200)
                        try:
                            (child / 'manifest.json').unlink(missing_ok=True)
                            _fsync_dir_path(child)
                        except Exception:
                            if need_chmod:
                                try:
                                    os.chmod(child, orig_mode)
                                except OSError:
                                    pass
                            raise
                _make_tree_writable(committed_dir)
                shutil.rmtree(committed_dir)
            except OSError as exc:
                if not suppress_post_commit_errors:
                    raise
                msg = f'Post-commit eviction cleanup warning for {committed_dir}: {exc}'
                self.post_commit_warnings.append(msg)
                _LOGGER.warning(msg)
                return
            try:
                _fsync_dir_path(self.root)
            except OSError as exc:
                msg = f'Post-commit root fsync warning after purging {committed_dir}: {exc}'
                self.post_commit_warnings.append(msg)
                _LOGGER.warning(msg)
        else:
            self.committed = True

    def rollback(self) -> None:
        if self.committed:
            return
        restored_any = False
        remaining: list[tuple[Path, Path]] = []
        for orig_path, staged_path in reversed(self.staged):
            try:
                should_restore = staged_path.exists() and not orig_path.exists()
            except OSError:
                remaining.append((orig_path, staged_path))
                continue
            if should_restore:
                try:
                    _rename_dir_preserving_mode(staged_path, orig_path)
                    restored_any = True
                except OSError:
                    remaining.append((orig_path, staged_path))
        self.staged = list(reversed(remaining))
        if restored_any:
            try:
                _fsync_dir_path(self.root)
            except OSError:
                pass
        if self.evict_dir is not None:
            try:
                if self.evict_dir.exists() and not any(self.evict_dir.iterdir()):
                    _make_tree_writable(self.evict_dir)
                    shutil.rmtree(self.evict_dir)
                    try:
                        _fsync_dir_path(self.root)
                    except OSError:
                        pass
            except OSError:
                pass


def _get_active_eviction_tx(root=None) -> Optional[_StagedEvictionTx]:
    root_path = BACKUP_ROOT if root is None else Path(root)
    key = os.path.realpath(str(root_path))
    tx_map = getattr(_EVICT_TX_STATE, 'tx_map', None)
    if not isinstance(tx_map, dict):
        return None
    return tx_map.get(key)


@contextmanager
def staged_eviction_scope(root=None):
    """开启跨 prune 与调用方终检的两阶段淘汰作用域；未显式 commit 前发生异常或校验失败时原子恢复所有暂存旧备份。"""
    root_path = BACKUP_ROOT if root is None else Path(root)
    key = os.path.realpath(str(root_path))
    with backup_root_lock(root_path):
        tx_map = getattr(_EVICT_TX_STATE, 'tx_map', None)
        if tx_map is None:
            tx_map = {}
            _EVICT_TX_STATE.tx_map = tx_map
        prev_tx = tx_map.get(key)
        tx = _StagedEvictionTx(root_path)
        tx_map[key] = tx
        try:
            yield tx
        finally:
            if prev_tx is None:
                tx_map.pop(key, None)
            else:
                tx_map[key] = prev_tx
            if not tx.committed:
                tx.rollback()


def recover_staged_evictions(root=None, *, active_evict_dir: Optional[Path] = None) -> list[str]:
    """在目录锁内恢复中断残留的未提交 .evict-* 旧备份，并清理已提交但未删净的 .evict-*。"""
    root_path = BACKUP_ROOT if root is None else Path(root)
    if not root_path.is_dir():
        return []
    active_resolved: Optional[Path] = None
    if active_evict_dir is not None:
        try:
            active_resolved = active_evict_dir.resolve()
        except OSError:
            active_resolved = None

    recovered: list[str] = []
    with backup_root_lock(root_path):
        for entry in sorted(root_path.iterdir(), key=lambda p: p.name):
            if not entry.name.startswith('.evict-'):
                continue
            try:
                if entry.is_symlink() or not entry.is_dir():
                    continue
                if active_resolved is not None and entry.resolve() == active_resolved:
                    continue
            except OSError:
                continue

            if (entry / '.committed').is_file():
                _make_tree_writable(entry)
                shutil.rmtree(entry)
                _fsync_dir_path(root_path)
                recovered.append(entry.name)
                continue

            from_committed_dir = entry.name.startswith('.evict-committed-')
            if from_committed_dir:
                backup_children = [
                    child for child in sorted(entry.iterdir(), key=lambda p: p.name)
                    if not child.is_symlink()
                    and child.is_dir()
                    and (child.name.startswith('before-') or child.name.startswith('data-center-'))
                ]
                if not backup_children:
                    _make_tree_writable(entry)
                    shutil.rmtree(entry)
                    _fsync_dir_path(root_path)
                    recovered.append(entry.name)
                    continue
                child_states = [_inspect_backup_state(child, verify_hash=True) for child in backup_children]
                if any(st == 'corrupt' for st in child_states):
                    _make_tree_writable(entry)
                    shutil.rmtree(entry)
                    _fsync_dir_path(root_path)
                    recovered.append(entry.name)
                    continue
                if any(st == 'unreadable' for st in child_states):
                    continue
                # All staged backup children remain complete/intact (commit failed before deletion began): fall through to restore them.

            restored_any = False
            for child in sorted(entry.iterdir(), key=lambda p: p.name):
                if child.is_symlink() or not child.is_dir():
                    continue
                if not (child.name.startswith('before-') or child.name.startswith('data-center-')):
                    continue
                dest = root_path / child.name
                if not dest.exists():
                    if from_committed_dir:
                        _seal_tree_readonly(child)
                    _rename_dir_preserving_mode(child, dest, strict_mode_restore=from_committed_dir)
                    restored_any = True
                    recovered.append(child.name)
            if restored_any:
                _fsync_dir_path(root_path)
            if entry.exists() and not any(entry.iterdir()):
                _make_tree_writable(entry)
                shutil.rmtree(entry)
                _fsync_dir_path(root_path)
    return recovered


def _folder_bytes_excluding(path: Path, exclude_dir: Optional[Path] = None) -> int:
    total = folder_bytes(path)
    if exclude_dir is not None and exclude_dir.exists():
        total = max(0, total - folder_bytes(exclude_dir))
    return total


def reclaim_orphaned_staging(root=None, *, protect=None) -> list[str]:
    """在共用目录锁内先恢复未提交 .evict-* 暂存备份，再回收上次进程崩溃遗留的孤立 .staging-* 临时目录。"""
    root_path = BACKUP_ROOT if root is None else Path(root)
    if not root_path.is_dir():
        return []
    protected_resolved = set()
    if protect:
        for item in protect:
            try:
                protected_resolved.add(Path(item).resolve())
            except OSError:
                continue

    removed: list[str] = []
    with backup_root_lock(root_path):
        active_tx = _get_active_eviction_tx(root_path)
        recover_staged_evictions(
            root_path,
            active_evict_dir=active_tx.evict_dir if active_tx is not None else None,
        )
        for entry in sorted(root_path.iterdir(), key=lambda p: p.name):
            if not entry.name.startswith('.staging-'):
                continue
            try:
                if entry.is_symlink() or not entry.is_dir():
                    continue
                if entry.resolve() in protected_resolved:
                    continue
                _make_tree_writable(entry)
                shutil.rmtree(entry)
                removed.append(entry.name)
            except FileNotFoundError:
                continue
            except OSError:
                continue
    return removed


def ensure_space(root=None):
    root_path = BACKUP_ROOT if root is None else Path(root)
    root_path.mkdir(parents=True, exist_ok=True)
    root_path.chmod(0o700)
    with backup_root_lock(root_path):
        reclaim_orphaned_staging(root_path)
        if shutil.disk_usage(root_path).free < MIN_FREE:
            raise BackupSpaceError('数据盘剩余不足40GiB，未备份，也未发布正式库')


def folder_bytes(path):
    total = 0
    try:
        children = list(path.rglob('*'))
    except FileNotFoundError:
        return 0
    for child in children:
        try:
            if child.is_file() and not child.is_symlink():
                total += child.stat().st_size
        except FileNotFoundError:
            continue
    return total


def _inspect_backup_state(path: Path, *, verify_hash: bool = False) -> str:
    """三态检验备份目录完整性：'complete' | 'corrupt' | 'unreadable'。

    仅将明确缺少清单/校验失败的目录判定为 'corrupt'；瞬时 I/O 读取错误（如非 FileNotFoundError 的 OSError）
    返回 'unreadable'，绝不能当作损坏目录误删完整备份。
    """
    try:
        if path.is_symlink() or path.name.startswith('.'):
            return 'corrupt'
        is_dir = path.is_dir()
    except OSError:
        return 'unreadable'
    if not is_dir:
        return 'corrupt'

    manifest_path = path / 'manifest.json'
    try:
        raw_manifest = manifest_path.read_text(encoding='utf-8')
    except (FileNotFoundError, NotADirectoryError, UnicodeDecodeError):
        return 'corrupt'
    except OSError:
        return 'unreadable'
    try:
        manifest = json.loads(raw_manifest)
    except (TypeError, ValueError):
        return 'corrupt'
    if not isinstance(manifest, dict):
        return 'corrupt'
    if manifest.get('status') not in (None, 'complete'):
        return 'corrupt'
    dbs = manifest.get('databases')
    if not isinstance(dbs, list):
        return 'corrupt'
    by_name = {
        str(item.get('name')): item
        for item in dbs
        if isinstance(item, dict) and item.get('name')
    }
    for name in REQUIRED_DBS:
        entry = by_name.get(name)
        db_file = path / name
        if not entry:
            return 'corrupt'
        exp_sha = str(entry.get('sha256') or '').strip()
        if not exp_sha:
            return 'corrupt'
        if 'quick_check' in entry or path.name.startswith('data-center-'):
            if entry.get('quick_check') != 'ok':
                return 'corrupt'
        try:
            if db_file.is_symlink():
                return 'corrupt'
            st = db_file.stat()
        except (FileNotFoundError, NotADirectoryError):
            return 'corrupt'
        except OSError:
            return 'unreadable'
        st_size = st.st_size
        if st_size <= 0:
            return 'corrupt'
        exp_bytes = entry.get('bytes')
        if isinstance(exp_bytes, int) and not isinstance(exp_bytes, bool):
            if st_size != exp_bytes:
                return 'corrupt'
        if verify_hash:
            digest = hashlib.sha256()
            try:
                with db_file.open('rb') as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b''):
                        digest.update(block)
            except (FileNotFoundError, NotADirectoryError):
                return 'corrupt'
            except OSError:
                return 'unreadable'
            if digest.hexdigest() != exp_sha:
                return 'corrupt'

    if path.name.startswith('before-'):
        expected_suffix = path.name.lower()
        images = manifest.get('images')
        if not isinstance(images, list) or len(images) != 2:
            return 'corrupt'
        expected_tags: dict[str, str] = {}
        for img_entry in images:
            if not isinstance(img_entry, dict):
                return 'corrupt'
            container = img_entry.get('container')
            rtag = img_entry.get('rollback_tag')
            image_id = img_entry.get('image_id')
            expected_tag = (
                f"myinvestmentsystem-{container.removeprefix('invest_')}:{expected_suffix}"
                if isinstance(container, str) and container in ('invest_backend', 'invest_frontend')
                else None
            )
            if (
                expected_tag is None
                or container in expected_tags
                or not isinstance(image_id, str)
                or not image_id.strip()
                or not isinstance(rtag, str)
                or rtag != expected_tag
            ):
                return 'corrupt'
            expected_tags[container] = rtag
        if set(expected_tags.keys()) != {'invest_backend', 'invest_frontend'}:
            return 'corrupt'

        rollback_path = path / 'rollback.compose.json'
        try:
            if rollback_path.is_symlink():
                return 'corrupt'
            raw_rollback = rollback_path.read_text(encoding='utf-8')
        except (FileNotFoundError, NotADirectoryError, UnicodeDecodeError):
            return 'corrupt'
        except OSError:
            return 'unreadable'
        try:
            rollback_doc = json.loads(raw_rollback)
        except (TypeError, ValueError):
            return 'corrupt'
        services = rollback_doc.get('services') if isinstance(rollback_doc, dict) else None
        if not isinstance(services, dict) or set(services.keys()) != {'backend', 'frontend'}:
            return 'corrupt'
        for svc_key, container in (('backend', 'invest_backend'), ('frontend', 'invest_frontend')):
            svc = services.get(svc_key)
            if not isinstance(svc, dict) or svc.get('image') != expected_tags[container]:
                return 'corrupt'

        is_legacy_v1 = (
            not any(k in manifest for k in _V2_CHECKPOINT_MARKERS)
            and set(manifest.keys()) == _LEGACY_CHECKPOINT_MANIFEST_KEYS
            and all(isinstance(manifest.get(k), str) and manifest[k].strip() for k in ('created_at', 'root', 'git_commit'))
        )
        if is_legacy_v1:
            for rel_path in REQUIRED_CHECKPOINT_FILES:
                min_bytes = 0 if rel_path == 'tracked-working-tree.patch' else 1
                fpath = path / rel_path
                try:
                    cur_walk = path
                    for part in Path(rel_path).parts:
                        cur_walk = cur_walk / part
                        if cur_walk.is_symlink():
                            return 'corrupt'
                    if not fpath.resolve().is_relative_to(path.resolve()):
                        return 'corrupt'
                    fst = fpath.stat()
                    if not stat.S_ISREG(fst.st_mode) or fst.st_size < min_bytes:
                        return 'corrupt'
                except (FileNotFoundError, NotADirectoryError):
                    return 'corrupt'
                except OSError:
                    return 'unreadable'
            return 'legacy'

        if 'manifest_version' in manifest:
            mv = manifest.get('manifest_version')
            if not isinstance(mv, int) or isinstance(mv, bool) or mv != CHECKPOINT_MANIFEST_VERSION:
                return 'corrupt'

        files_meta = manifest.get('files')
        if not isinstance(files_meta, list):
            return 'corrupt'
        files_by_path: dict[str, dict] = {}
        for item in files_meta:
            if not isinstance(item, dict):
                return 'corrupt'
            rel_path = item.get('path')
            if (
                not isinstance(rel_path, str)
                or not rel_path
                or rel_path.startswith('/')
                or '\\' in rel_path
                or '..' in Path(rel_path).parts
                or rel_path in files_by_path
            ):
                return 'corrupt'
            files_by_path[rel_path] = item
        if not set(REQUIRED_CHECKPOINT_FILES).issubset(files_by_path.keys()):
            return 'corrupt'

        for rel_path, entry in files_by_path.items():
            min_bytes = 0 if rel_path == 'tracked-working-tree.patch' else 1
            exp_bytes = entry.get('bytes')
            exp_sha = str(entry.get('sha256') or '').strip().lower()
            if (
                not isinstance(exp_bytes, int)
                or isinstance(exp_bytes, bool)
                or exp_bytes < min_bytes
                or not _is_valid_sha256_hex(exp_sha)
            ):
                return 'corrupt'
            fpath = path / rel_path
            try:
                cur_walk = path
                for part in Path(rel_path).parts:
                    cur_walk = cur_walk / part
                    if cur_walk.is_symlink():
                        return 'corrupt'
                if not fpath.resolve().is_relative_to(path.resolve()):
                    return 'corrupt'
                fst = fpath.stat()
                if not stat.S_ISREG(fst.st_mode) or fst.st_size != exp_bytes:
                    return 'corrupt'
                if verify_hash and _sha256_file(fpath) != exp_sha:
                    return 'corrupt'
            except (FileNotFoundError, NotADirectoryError):
                return 'corrupt'
            except OSError:
                return 'unreadable'
    return 'complete'


def is_complete_backup(path: Path, *, verify_hash: bool = False) -> bool:
    """校验备份快照目录是否已完成发布并携带两库完整性清单（防止未完成/残缺备份顶替完整快照）。"""
    return _inspect_backup_state(path, verify_hash=verify_hash) == 'complete'


def migrate_legacy_checkpoint_manifest(path) -> bool:
    """显式将 9eec033 旧格式完整检查点迁移升级为 manifest_version=2（原子写入完整文件哈希清单）。"""
    ckpt_path = Path(path)
    with backup_root_lock(ckpt_path.parent):
        state = _inspect_backup_state(ckpt_path, verify_hash=True)
        if state == 'complete':
            return False
        if state != 'legacy':
            raise RuntimeError(f'Checkpoint is not a valid legacy v1 checkpoint ({state}): {ckpt_path}')
        manifest_path = ckpt_path / 'manifest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        files_meta = [
            {
                'path': rel_path,
                'bytes': (ckpt_path / rel_path).stat().st_size,
                'sha256': _sha256_file(ckpt_path / rel_path),
            }
            for rel_path in REQUIRED_CHECKPOINT_FILES
        ]
        manifest['manifest_version'] = CHECKPOINT_MANIFEST_VERSION
        manifest['status'] = 'complete'
        manifest['files'] = files_meta
        _atomic_write_json(manifest_path, manifest)
        if _inspect_backup_state(ckpt_path, verify_hash=True) != 'complete':
            raise RuntimeError(f'Migrated checkpoint failed v2 verification: {ckpt_path}')
        return True


def _day_key(name):
    stamp = name.split('-', 2)[-1]
    return stamp[:8] if len(stamp) >= 8 and stamp[:8].isdigit() else None


def _read_manifest_publish_seq(path: Path, ledger_dir_seq: dict):
    try:
        manifest = json.loads((path / 'manifest.json').read_text(encoding='utf-8'))
        if isinstance(manifest, dict):
            pseq = manifest.get('publish_seq')
            if isinstance(pseq, int) and not isinstance(pseq, bool):
                return pseq
    except (OSError, TypeError, ValueError):
        pass
    lseq = ledger_dir_seq.get(path.name)
    if isinstance(lseq, int) and not isinstance(lseq, bool):
        return lseq
    return None


def prune(root=None, now=None, max_bytes=MAX_BYTES, protect=None, require_protected_complete: bool = False):
    root = BACKUP_ROOT if root is None else Path(root)
    now = now or datetime.now(SHANGHAI)
    if not root.is_dir():
        return []
    protected_resolved = set()
    if protect:
        for item in protect:
            try:
                protected_resolved.add(Path(item).resolve())
            except OSError:
                continue

    with backup_root_lock(root):
        outer_tx = _get_active_eviction_tx(root)
        removed = reclaim_orphaned_staging(root, protect=protect)
        ledger_dir_seq = _read_seq_ledger(root / '.backup-seq.json', strict=False).get('dir_seq', {})
        entries = [
            p for p in root.iterdir()
            if p.is_dir() and not p.is_symlink() and not p.name.startswith('.')
        ]
        # 三态内容校验：仅清理确认 'corrupt' 的残缺目录；遇到 'unreadable' 瞬时读取错误绝不删除完整备份
        state_map = {
            p: _inspect_backup_state(p, verify_hash=True)
            for p in entries
            if p.name.startswith('before-') or p.name.startswith('data-center-')
        }

        def _verify_protected_fresh() -> None:
            if not (require_protected_complete and protect):
                return
            for item in protect:
                cand = Path(item)
                try:
                    cand.resolve()
                except OSError as exc:
                    raise RuntimeError(f'Protected published backup path unreadable: {cand}') from exc
                fresh_state = _inspect_backup_state(cand, verify_hash=True)
                if fresh_state != 'complete':
                    raise RuntimeError(
                        f'Protected published backup failed integrity verification ({fresh_state}): {cand}'
                    )

        if require_protected_complete and protect:
            state_by_resolved: dict[Path, str] = {}
            for sp, sst in state_map.items():
                try:
                    state_by_resolved[sp.resolve()] = sst
                except OSError:
                    continue
            for item in protect:
                cand = Path(item)
                try:
                    cand_res = cand.resolve()
                except OSError as exc:
                    raise RuntimeError(f'Protected published backup path unreadable: {cand}') from exc
                matched_state = state_by_resolved.get(cand_res)
                if matched_state is None:
                    matched_state = _inspect_backup_state(cand, verify_hash=True)
                if matched_state != 'complete':
                    raise RuntimeError(
                        f'Protected published backup failed integrity verification ({matched_state}): {cand}'
                    )

        def _is_protected(path: Path) -> bool:
            try:
                return path.resolve() in protected_resolved
            except OSError:
                return False

        def _ckpt_sort_key(path: Path):
            pseq = _read_manifest_publish_seq(path, ledger_dir_seq)
            if isinstance(pseq, int) and not isinstance(pseq, bool):
                return (1, pseq, path.name)
            return (0, 0, path.name)

        complete_checkpoints = sorted(
            (p for p in entries if p.name.startswith('before-') and state_map.get(p) == 'complete'),
            key=_ckpt_sort_key,
        )
        complete_dailies = sorted(
            (p for p in entries if p.name.startswith('data-center-') and state_map.get(p) == 'complete'),
            key=lambda p: p.name,
        )
        incomplete_orphans = sorted(
            (
                p for p in entries
                if (p.name.startswith('data-center-') or p.name.startswith('before-'))
                and state_map.get(p) == 'corrupt'
                and not _is_protected(p)
            ),
            key=lambda p: p.name,
        )

        def delete(path):
            if _is_protected(path):
                return
            if not path.exists():
                return
            try:
                _make_tree_writable(path)
                shutil.rmtree(path)
                removed.append(path.name)
            except FileNotFoundError:
                return

        # 先清理确认损坏的残缺目录，绝不允许损坏目录在按天归并或容量回收中淘汰任何完整备份
        for path in incomplete_orphans:
            delete(path)

        # 在淘汰任何历史健康日备/检查点之前再次实地校验受保护的新备份，防止首次扫描后发生静默等长损坏
        _verify_protected_fresh()

        local_tx_cm = (
            staged_eviction_scope(root)
            if (outer_tx is None and require_protected_complete and protect)
            else nullcontext(outer_tx)
        )
        with local_tx_cm as active_tx:
            def evict_healthy(path):
                if _is_protected(path) or not path.exists():
                    return
                if active_tx is not None:
                    if active_tx.stage(path):
                        removed.append(path.name)
                else:
                    delete(path)

            by_day = {}
            for path in complete_dailies:
                day = _day_key(path.name)
                if day is None:
                    continue
                by_day.setdefault(day, []).append(path)
            kept_daily = []
            for group in by_day.values():
                group.sort(key=lambda p: (_is_protected(p), p.name))
                for path in group[:-1]:
                    evict_healthy(path)
                kept_daily.append(group[-1])
            kept_daily.sort(key=lambda p: p.name)
            daily_keep = set(kept_daily[-DAILY_KEEP:])
            weeks = {(now - timedelta(weeks=i)).date().isocalendar()[:2] for i in range(WEEKLY_KEEP)}
            weekly = {}
            for path in kept_daily:
                day = _day_key(path.name)
                key = datetime.strptime(day, '%Y%m%d').date().isocalendar()[:2]
                if key in weeks:
                    weekly[key] = path
            weekly_keep = set(weekly.values())
            for path in kept_daily:
                if path not in daily_keep and path not in weekly_keep:
                    evict_healthy(path)
            if len(complete_checkpoints) > CHECKPOINT_KEEP:
                protected_ckpts = [p for p in complete_checkpoints if _is_protected(p)]
                non_protected_ckpts = [p for p in complete_checkpoints if not _is_protected(p)]
                non_prot_keep = max(0, CHECKPOINT_KEEP - len(protected_ckpts))
                drop_ckpts = non_protected_ckpts[:-non_prot_keep] if non_prot_keep > 0 else non_protected_ckpts
                for path in drop_ckpts:
                    evict_healthy(path)
            while _folder_bytes_excluding(root, active_tx.evict_dir if active_tx is not None else None) > max_bytes:
                victims = sorted(
                    (
                        p for p in root.iterdir()
                        if p.is_dir()
                        and not p.is_symlink()
                        and not p.name.startswith('.')
                        and p.name.startswith('data-center-')
                        and state_map.get(p) == 'complete'
                        and not _is_protected(p)
                        and p.resolve() not in {x.resolve() for x in weekly_keep}
                    ),
                    key=lambda p: p.name,
                )
                if not victims:
                    break
                evict_healthy(victims[0])
            if outer_tx is None and active_tx is not None:
                _verify_protected_fresh()
                active_tx.commit()
        return removed
