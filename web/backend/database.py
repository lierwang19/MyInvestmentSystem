
import ctypes
import sqlite3
import os
import stat
import sys
import logging
import threading
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

from web.backend.config import USER_DB_PATH
from web.backend.time_utils import sh_timestamp_str

DB_PATH = USER_DB_PATH

def get_db_connection():
    """DEPRECATED: Use get_db() context manager instead. Kept for backward compatibility only."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

from contextlib import contextmanager

@contextmanager
def get_db():
    """Context manager for safe DB access. Usage: `with get_db() as conn:`"""
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    # WAL: 定时任务/API/行情轮询并发写入时，避免 "database is locked"。
    # user_data.db 是低频写入的核心账户账本，使用 synchronous=FULL 保证断电不丢已提交事务。
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=FULL")
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def get_db_readonly(db_path: str = None):
    """Strict read-only context manager for user_data.db (no WAL pragma, no writes)."""
    target_path = db_path or DB_PATH
    if not target_path or not os.path.exists(target_path):
        yield None
        return
    uri = Path(target_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA query_only=ON")
    try:
        yield conn
    finally:
        conn.close()

from web.backend.config import PROJECT_ROOT, MARKET_DB_PATH, REFERENCE_DB_PATH

@contextmanager
def get_reference_db():
    """Read-write context manager for reference_data.db (public foundation & rebuildable caches)."""
    conn = sqlite3.connect(REFERENCE_DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def get_reference_db_readonly(db_path: str = None):
    """Strict read-only context manager for reference_data.db (no DDL, no WAL/cache writes)."""
    target_path = db_path or REFERENCE_DB_PATH
    if not target_path or not os.path.exists(target_path):
        yield None
        return
    uri = Path(target_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA query_only=ON")
    try:
        yield conn
    finally:
        conn.close()


def init_reference_db(db_path: str = None):
    """Initialize public reference & rebuildable cache tables in reference_data.db (or custom db_path)."""
    target_path = db_path or REFERENCE_DB_PATH
    conn = sqlite3.connect(target_path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")
    try:
        c = conn.cursor()
        c.execute('''
        CREATE TABLE IF NOT EXISTS fx_rates (
            trade_date   TEXT NOT NULL,
            pair         TEXT NOT NULL DEFAULT 'HKDCNY',
            settle_buy   REAL,
            settle_sell  REAL,
            ref_buy      REAL,
            ref_sell     REAL,
            mid_rate     REAL NOT NULL,
            source       TEXT DEFAULT 'sse',
            updated_at   TEXT,
            PRIMARY KEY (trade_date, pair)
        )
        ''')
        c.execute('''
        CREATE TABLE IF NOT EXISTS industry_valuation_daily (
            trade_date   TEXT NOT NULL,
            level        TEXT NOT NULL,
            industry     TEXT NOT NULL,
            parent_l1    TEXT NOT NULL DEFAULT '',
            pb_median    REAL,
            pb_count     INTEGER NOT NULL DEFAULT 0,
            pe_median    REAL,
            pe_count     INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (level, industry, trade_date)
        )
        ''')
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_ind_val_daily_date "
            "ON industry_valuation_daily(level, trade_date)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_ind_val_daily_lookup "
            "ON industry_valuation_daily(level, industry, trade_date)"
        )
        c.execute('''
        CREATE TABLE IF NOT EXISTS industry_valuation_summary (
            level        TEXT NOT NULL,
            industry     TEXT NOT NULL,
            parent_l1    TEXT NOT NULL DEFAULT '',
            window_years INTEGER NOT NULL,
            asof_date    TEXT NOT NULL,
            sample_days  INTEGER NOT NULL DEFAULT 0,
            stock_count  INTEGER NOT NULL DEFAULT 0,
            pb_current   REAL,
            pb_p0        REAL,
            pb_p10       REAL,
            pb_p20       REAL,
            pb_p50       REAL,
            pb_p80       REAL,
            pb_pct       REAL,
            pe_current   REAL,
            pe_p0        REAL,
            pe_p10       REAL,
            pe_p20       REAL,
            pe_p50       REAL,
            pe_p80       REAL,
            pe_pct       REAL,
            source_stamp TEXT DEFAULT '',
            updated_at   TEXT,
            PRIMARY KEY (level, industry, window_years)
        )
        ''')
        existing_iv_cols = {
            r[1] for r in c.execute("PRAGMA table_info(industry_valuation_summary)").fetchall()
        }
        for col, col_ddl in (
            ("pb_p0", "REAL"),
            ("pe_p0", "REAL"),
            ("pb_p10", "REAL"),
            ("pe_p10", "REAL"),
            ("source_stamp", "TEXT DEFAULT ''"),
        ):
            if col not in existing_iv_cols:
                c.execute(f"ALTER TABLE industry_valuation_summary ADD COLUMN {col} {col_ddl}")
        c.execute('''
        CREATE TABLE IF NOT EXISTS hk_stocks (
            ts_code TEXT PRIMARY KEY,
            name TEXT,
            sector TEXT DEFAULT '港股',
            synced_at TEXT
        )
        ''')
        c.execute('''
        CREATE TABLE IF NOT EXISTS ipo_calendar (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            market TEXT NOT NULL,
            board TEXT,
            ts_code TEXT NOT NULL,
            sub_code TEXT,
            name TEXT NOT NULL,
            subscribe_date TEXT NOT NULL,
            issue_price REAL,
            apply_limit REAL,
            lottery_date TEXT,
            listing_date TEXT,
            source TEXT,
            updated_at TEXT,
            UNIQUE(ts_code, subscribe_date)
        )
        ''')
        c.execute("CREATE INDEX IF NOT EXISTS idx_ipo_subscribe_date ON ipo_calendar(subscribe_date)")
        c.execute('''
        CREATE TABLE IF NOT EXISTS reference_price_cache (
            ts_code TEXT PRIMARY KEY,
            as_of_day TEXT NOT NULL,
            cache_token TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        ''')
        c.execute("CREATE INDEX IF NOT EXISTS idx_ref_price_cache_ver ON reference_price_cache(as_of_day, cache_token)")
        c.execute('''
        CREATE TABLE IF NOT EXISTS drip_sync_progress (
            ts_code          TEXT PRIMARY KEY,
            priority         INTEGER DEFAULT 99,
            last_price_date  TEXT,
            last_val_date    TEXT,
            fail_count       INTEGER DEFAULT 0,
            last_fail_at     TEXT,
            last_sync_at     TEXT,
            cycle_seq        INTEGER DEFAULT 0
        )
        ''')
        conn.commit()
    finally:
        conn.close()
    logger.info(f"✅ Reference database initialized at {target_path}")


LEGACY_REFERENCE_TABLES = (
    "industry_valuation_daily",
    "industry_valuation_summary",
    "fx_rates",
    "hk_stocks",
    "ipo_calendar",
    "reference_price_cache",
    "drip_sync_progress",
)

# 各公共表的真实业务唯一键与迁移时应排除的自增代理键（严格对应 init_reference_db 建表列名）
LEGACY_REFERENCE_TABLE_SPECS = {
    "industry_valuation_daily": {"keys": ("level", "industry", "trade_date"), "skip_cols": ()},
    "industry_valuation_summary": {"keys": ("level", "industry", "window_years"), "skip_cols": ()},
    "fx_rates": {"keys": ("trade_date", "pair"), "skip_cols": ()},
    "hk_stocks": {"keys": ("ts_code",), "skip_cols": ()},
    "ipo_calendar": {"keys": ("ts_code", "subscribe_date"), "skip_cols": ("id",)},
    "reference_price_cache": {"keys": ("ts_code",), "skip_cols": ()},
    "drip_sync_progress": {"keys": ("ts_code",), "skip_cols": ()},
}


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _verify_migrated_business_keys(
    ucon,
    rcon,
    tbl: str,
    keys: tuple[str, ...],
    common_cols: list[str],
) -> int:
    """逐批校验源表每条记录的业务唯一键与共有列值均与目标表一致，避免 INSERT OR IGNORE 静默丢行或同键异值丢失后误删源表。"""
    q_tbl = _quote_ident(tbl)
    q_keys = ", ".join(_quote_ident(k) for k in keys)
    q_cols = ", ".join(_quote_ident(c) for c in common_cols)
    key_indices = [common_cols.index(k) for k in keys]
    cur = ucon.execute(f"SELECT {q_cols} FROM {q_tbl}")
    verified = 0
    batch_size = 300  # 300 * max 3 cols = 900 params (< SQLite 999 limit)
    while True:
        batch = cur.fetchmany(batch_size)
        if not batch:
            break
        src_by_key = {}
        for row in batch:
            key_tuple = tuple(row[i] for i in key_indices)
            if any(v is None for v in key_tuple):
                raise RuntimeError(f"源表 {tbl} 存在空业务键 {keys}，拒绝删除源表")
            src_by_key[key_tuple] = tuple(row)

        key_list = list(src_by_key.keys())
        if len(keys) == 1:
            placeholders = ", ".join("?" * len(key_list))
            params = [k[0] for k in key_list]
            dst_rows = rcon.execute(
                f"SELECT {q_cols} FROM {q_tbl} WHERE {_quote_ident(keys[0])} IN ({placeholders})",
                params,
            ).fetchall()
        else:
            row_ph = "(" + ", ".join("?" * len(keys)) + ")"
            values_sql = ", ".join([row_ph] * len(key_list))
            params = [v for k in key_list for v in k]
            dst_rows = rcon.execute(
                f"SELECT {q_cols} FROM {q_tbl} WHERE ({q_keys}) IN (VALUES {values_sql})",
                params,
            ).fetchall()

        dst_by_key = {tuple(r[i] for i in key_indices): tuple(r) for r in dst_rows}
        if len(dst_by_key) != len(src_by_key):
            raise RuntimeError(
                f"目标表 {tbl} 业务键校验失败：本批期望 {len(src_by_key)} 条，目标仅存在 {len(dst_by_key)} 条（可能因 NOT NULL 或约束冲突被静默跳过），拒绝删除源表"
            )
        for k, src_vals in src_by_key.items():
            if dst_by_key.get(k) != src_vals:
                raise RuntimeError(
                    f"目标表 {tbl} 存在同业务键异值冲突 (key={k})，为防静默丢弃源记录已中止迁移并保留源表"
                )
        verified += len(src_by_key)
    return verified


def migrate_legacy_reference_tables(
    user_db_path: str = None,
    ref_db_path: str = None,
    drop_old: bool = True,
):
    """安全幂等地将旧版 user_data.db（或旧备份恢复后）中残留的 7 张公共表迁入 reference_data.db。

    - 在源库使用 BEGIN IMMEDIATE 冻结并发写入，防止迁移期间数据变动丢失；
    - 按业务键迁入目标库（ipo_calendar 跳过自增 id 由目标库重新分配），避免同 id 不同业务键被静默跳过；
    - 目标库使用 synchronous=FULL 并在删源前逐批校验源表全部业务键均已落库且完成 WAL checkpoint，
      校验任一失败均回滚并保留源表。
    """
    src_path = user_db_path or DB_PATH
    dst_path = ref_db_path or REFERENCE_DB_PATH
    init_reference_db(dst_path)
    if not os.path.isfile(src_path):
        return {}

    ucon = None
    rcon = None
    migrated = {}
    try:
        ucon = sqlite3.connect(src_path, timeout=30, isolation_level=None)
        rcon = sqlite3.connect(dst_path, timeout=30)
        rcon.execute("PRAGMA journal_mode=WAL")
        rcon.execute("PRAGMA synchronous=FULL")

        u_tables = {
            r[0] for r in ucon.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        present = [t for t in LEGACY_REFERENCE_TABLES if t in u_tables]
        if not present:
            return migrated

        ucon.execute("BEGIN IMMEDIATE")
        rcon.execute("BEGIN IMMEDIATE")
        try:
            for tbl in present:
                spec = LEGACY_REFERENCE_TABLE_SPECS[tbl]
                keys = spec["keys"]
                skip_cols = set(spec["skip_cols"])
                q_tbl = _quote_ident(tbl)
                src_cnt = ucon.execute(f"SELECT COUNT(*) FROM {q_tbl}").fetchone()[0]
                common_cols = []
                if src_cnt > 0:
                    cols = [r[1] for r in ucon.execute(f"PRAGMA table_info({q_tbl})").fetchall()]
                    ref_cols = [r[1] for r in rcon.execute(f"PRAGMA table_info({q_tbl})").fetchall()]
                    common_cols = [c for c in cols if c in ref_cols and c not in skip_cols]
                    missing_keys = [k for k in keys if k not in common_cols]
                    if missing_keys:
                        raise RuntimeError(f"源表 {tbl} 缺少必要业务键列 {missing_keys}，拒绝迁移删表")
                    col_list = ", ".join(_quote_ident(c) for c in common_cols)
                    placeholders = ", ".join("?" * len(common_cols))
                    cur = ucon.execute(f"SELECT {col_list} FROM {q_tbl}")
                    while True:
                        batch = cur.fetchmany(50000)
                        if not batch:
                            break
                        rcon.executemany(
                            f"INSERT OR IGNORE INTO {q_tbl} ({col_list}) VALUES ({placeholders})",
                            batch,
                        )
                # 复核源表行数未被修改且所有源业务键与值均与目标表一致（全部通过前不提交目标库）
                src_cnt_after = ucon.execute(f"SELECT COUNT(*) FROM {q_tbl}").fetchone()[0]
                dst_cnt = rcon.execute(f"SELECT COUNT(*) FROM {q_tbl}").fetchone()[0]
                if src_cnt_after != src_cnt:
                    raise RuntimeError(f"源表 {tbl} 在迁移期间发生变化: {src_cnt} -> {src_cnt_after}")
                verified_keys = (
                    _verify_migrated_business_keys(ucon, rcon, tbl, keys, common_cols) if src_cnt > 0 else 0
                )
                migrated[tbl] = {"src_rows": src_cnt, "dst_rows": dst_cnt, "verified_keys": verified_keys}

            # 全部表校验通过后才一次性提交目标库并执行 WAL checkpoint，随后删源表并提交源库
            rcon.commit()
            ckpt = rcon.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            if ckpt and int(ckpt[0] or 0) != 0:
                logger.warning("reference_data.db checkpoint busy=%s log=%s checkpointed=%s", ckpt[0], ckpt[1], ckpt[2])

            if drop_old:
                for tbl in present:
                    ucon.execute(f"DROP TABLE IF EXISTS {_quote_ident(tbl)}")
            ucon.execute("COMMIT")
            if migrated:
                logger.info("✅ Migrated legacy public tables to reference_data.db: %s", migrated)
        except Exception:
            try:
                rcon.rollback()
            except Exception:
                pass
            try:
                ucon.execute("ROLLBACK")
            except Exception:
                pass
            raise
    finally:
        if rcon is not None:
            rcon.close()
        if ucon is not None:
            ucon.close()
    return migrated

_OPEN_MARKET_DB_TOKENS_LOCK = threading.Lock()
_OPEN_MARKET_DB_TOKENS: dict[int, tuple[tuple, Optional[int]]] = {}
_SQLITE_LIB_LOCK = threading.Lock()
_SQLITE_LIB_HANDLE = None
_SQLITE_LIB_LOADED = False


def _verify_sqlite_library(candidate) -> bool:
    """严格证明 candidate C 库句柄与当前 Python sqlite3 来自完全同一 SQLite 实例且指针偏移/Unix VFS 结构匹配。"""
    required_syms = (
        "sqlite3_libversion",
        "sqlite3_libversion_number",
        "sqlite3_sourceid",
        "sqlite3_compileoption_get",
        "sqlite3_memory_used",
        "sqlite3_vfs_find",
        "sqlite3_db_filename",
        "sqlite3_file_control",
        "sqlite3_get_autocommit",
    )
    for sym in required_syms:
        if not hasattr(candidate, sym):
            return False

    candidate.sqlite3_libversion.argtypes = []
    candidate.sqlite3_libversion.restype = ctypes.c_char_p
    candidate.sqlite3_libversion_number.argtypes = []
    candidate.sqlite3_libversion_number.restype = ctypes.c_int
    candidate.sqlite3_sourceid.argtypes = []
    candidate.sqlite3_sourceid.restype = ctypes.c_char_p
    candidate.sqlite3_compileoption_get.argtypes = [ctypes.c_int]
    candidate.sqlite3_compileoption_get.restype = ctypes.c_char_p
    candidate.sqlite3_memory_used.argtypes = []
    candidate.sqlite3_memory_used.restype = ctypes.c_int64
    candidate.sqlite3_vfs_find.argtypes = [ctypes.c_char_p]
    candidate.sqlite3_vfs_find.restype = ctypes.c_void_p
    candidate.sqlite3_db_filename.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    candidate.sqlite3_db_filename.restype = ctypes.c_char_p
    candidate.sqlite3_file_control.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_void_p,
    ]
    candidate.sqlite3_file_control.restype = ctypes.c_int
    candidate.sqlite3_get_autocommit.argtypes = [ctypes.c_void_p]
    candidate.sqlite3_get_autocommit.restype = ctypes.c_int

    probe = None
    try:
        probe = sqlite3.connect(":memory:", isolation_level=None)
        py_ver, py_sid = probe.execute("SELECT sqlite_version(), sqlite_source_id()").fetchone()
        raw_ver = candidate.sqlite3_libversion()
        raw_sid = candidate.sqlite3_sourceid()
        if not raw_ver or not raw_sid:
            return False
        c_ver = raw_ver.decode("ascii")
        c_sid = raw_sid.decode("ascii")
        major, minor, patch = sqlite3.sqlite_version_info[:3]
        expected_ver_num = major * 1_000_000 + minor * 1_000 + patch
        if (
            c_ver != py_ver
            or c_ver != sqlite3.sqlite_version
            or c_sid != py_sid
            or candidate.sqlite3_libversion_number() != expected_ver_num
        ):
            return False

        py_opts = {str(r[0]) for r in probe.execute("PRAGMA compile_options").fetchall()}
        c_opts = set()
        idx = 0
        while True:
            opt = candidate.sqlite3_compileoption_get(idx)
            if not opt:
                break
            c_opts.add(opt.decode("ascii"))
            idx += 1
        if c_opts != py_opts:
            return False

        # 同进程活跃分配器实例证明：向当前 sqlite3 连接插入大 BLOB，C 侧 sqlite3_memory_used() 必须同步上升
        m0 = candidate.sqlite3_memory_used()
        probe.execute("CREATE TABLE _p(x BLOB)")
        probe.execute("INSERT INTO _p VALUES (zeroblob(1048576))")
        m1 = candidate.sqlite3_memory_used()
        if m1 - m0 < 524288:
            probe.execute("INSERT INTO _p VALUES (zeroblob(1048576))")
            m2 = candidate.sqlite3_memory_used()
            if m2 - m1 < 524288:
                return False

        # 验证 CPython pysqlite_Connection->db 指针偏移与事务状态完全一致
        ptr_sz = ctypes.sizeof(ctypes.c_void_p)
        db_ptr = ctypes.c_void_p.from_address(id(probe) + 2 * ptr_sz).value
        if not db_ptr:
            return False
        if candidate.sqlite3_db_filename(db_ptr, b"main") != b"":
            return False
        if candidate.sqlite3_get_autocommit(db_ptr) != 1:
            return False
        probe.execute("BEGIN")
        try:
            if candidate.sqlite3_get_autocommit(db_ptr) != 0:
                return False
        finally:
            probe.execute("ROLLBACK")
        if candidate.sqlite3_get_autocommit(db_ptr) != 1:
            return False

        # 验证 unix VFS 结构体头部布局与已注册指针
        unix_vfs = candidate.sqlite3_vfs_find(b"unix")
        if not unix_vfs:
            return False
        vfs_ver = ctypes.c_int.from_address(unix_vfs).value
        vfs_sz_osfile = ctypes.c_int.from_address(unix_vfs + 4).value
        vfs_zname = ctypes.c_char_p.from_address(unix_vfs + 24).value
        if (
            vfs_ver not in (1, 2, 3)
            or not (4 * ptr_sz <= vfs_sz_osfile <= 4096)
            or vfs_zname != b"unix"
        ):
            return False

        return True
    except (OSError, AttributeError, ValueError, TypeError, UnicodeDecodeError, sqlite3.Error):
        return False
    finally:
        if probe is not None:
            try:
                probe.close()
            except Exception:
                pass


def _get_libsqlite3():
    """仅以 RTLD_NOLOAD 从当前 _sqlite3 绑定的同源实例获取并自证 SQLite C API；静态/异源构建安全降级为 None。"""
    global _SQLITE_LIB_HANDLE, _SQLITE_LIB_LOADED
    if _SQLITE_LIB_LOADED:
        return _SQLITE_LIB_HANDLE
    with _SQLITE_LIB_LOCK:
        if _SQLITE_LIB_LOADED:
            return _SQLITE_LIB_HANDLE
        lib = None
        rtld_noload = getattr(os, "RTLD_NOLOAD", 0)
        if (
            rtld_noload
            and sys.implementation.name == "cpython"
            and sys.platform.startswith("linux")
            and ctypes.sizeof(ctypes.c_void_p) == 8
            and sys.version_info[:2] in ((3, 11), (3, 12), (3, 13))
        ):
            try:
                import _sqlite3  # noqa: WPS433

                so_path = getattr(_sqlite3, "__file__", None)
                if isinstance(so_path, str) and so_path:
                    candidate = ctypes.CDLL(so_path, mode=rtld_noload)
                    if _verify_sqlite_library(candidate):
                        lib = candidate
            except OSError:
                lib = None
        _SQLITE_LIB_HANDLE = lib
        _SQLITE_LIB_LOADED = True
        return _SQLITE_LIB_HANDLE


def _extract_sqlite_conn_fd(conn) -> Optional[tuple[str, int, os.stat_result, bytes]]:
    """直接从已自证同源的 CPython sqlite3.Connection 结构提取真实 main db 路径与内核 fd，彻底避免跨实例解引用或无关 FD 误认。"""
    if (
        type(conn) is not sqlite3.Connection
        or sys.implementation.name != "cpython"
        or not sys.platform.startswith("linux")
        or ctypes.sizeof(ctypes.c_void_p) != 8
        or sys.version_info[:2] not in ((3, 11), (3, 12), (3, 13))
    ):
        return None
    lib = _get_libsqlite3()
    if lib is None:
        return None
    try:
        ptr_sz = ctypes.sizeof(ctypes.c_void_p)
        db_ptr = ctypes.c_void_p.from_address(id(conn) + 2 * ptr_sz).value
        if not db_ptr:
            return None
        raw_fn = lib.sqlite3_db_filename(db_ptr, b"main")
        if not raw_fn:
            return None
        conn_real_path = os.path.realpath(os.fsdecode(raw_fn))
        fp = ctypes.c_void_p()
        # SQLITE_FCNTL_FILE_POINTER = 7
        rc = lib.sqlite3_file_control(db_ptr, b"main", 7, ctypes.byref(fp))
        if rc != 0 or not fp.value:
            return None
        vfs_ptr = ctypes.c_void_p.from_address(fp.value + ptr_sz).value
        if not vfs_ptr:
            return None
        vfs_ver = ctypes.c_int.from_address(vfs_ptr).value
        vfs_sz_osfile = ctypes.c_int.from_address(vfs_ptr + 4).value
        zname = ctypes.c_char_p.from_address(vfs_ptr + 24).value
        if (
            not zname
            or not (zname == b"unix" or zname.startswith(b"unix-"))
            or lib.sqlite3_vfs_find(zname) != vfs_ptr
            or vfs_ver not in (1, 2, 3)
            or not (4 * ptr_sz <= vfs_sz_osfile <= 4096)
        ):
            return None
        db_fd = ctypes.c_int.from_address(fp.value + 3 * ptr_sz).value
        if db_fd < 0:
            return None
        fst = os.fstat(db_fd)
        if not stat.S_ISREG(fst.st_mode):
            return None
        lk = os.readlink(f"/proc/self/fd/{db_fd}")
        if lk != conn_real_path:
            return None
        hdr = os.pread(db_fd, 100, 0)
        if len(hdr) < 100 or hdr[:16] != b"SQLite format 3\x00":
            return None
        return conn_real_path, db_fd, fst, hdr
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def market_db_file_token(db_path: Optional[str]) -> Optional[tuple]:
    """仅基于 market.db 主文件与 WAL/SHM 元信息构建只读文件版本令牌（零 SQL 查询）。"""
    if not db_path:
        return None
    try:
        real_path = os.path.realpath(db_path)
        if not os.path.isfile(real_path):
            return None
        st = os.stat(real_path)
        with open(real_path, "rb") as f:
            hdr = f.read(100)
        hdr_24_28 = hdr[24:28] if len(hdr) >= 28 else b""
        hdr_40_44 = hdr[40:44] if len(hdr) >= 44 else b""

        wal_path = real_path + "-wal"
        wal_sig = None
        try:
            wst = os.stat(wal_path)
            whead = b""
            wtail = b""
            if wst.st_size > 0:
                with open(wal_path, "rb") as wf:
                    whead = wf.read(32)
                    if wst.st_size > 32:
                        wf.seek(max(0, wst.st_size - 32))
                        wtail = wf.read(32)
            wal_sig = (wst.st_dev, wst.st_ino, wst.st_size, wst.st_mtime_ns, whead, wtail)
        except FileNotFoundError:
            wal_sig = None

        shm_path = real_path + "-shm"
        shm_sig = None
        try:
            sst = os.stat(shm_path)
            shead = b""
            if sst.st_size > 0:
                with open(shm_path, "rb") as sf:
                    # 仅取 WalIndexHdr 双份副本 [0:96] 与 nBackfill [96:100]；
                    # 避开读者会改写的 shm st_mtime_ns 与 aReadMark [100:120] 噪音。
                    shead = sf.read(100)
            shm_sig = (sst.st_dev, sst.st_ino, sst.st_size, shead)
        except FileNotFoundError:
            shm_sig = None

        return (
            real_path,
            st.st_dev,
            st.st_ino,
            st.st_size,
            st.st_mtime_ns,
            hdr_24_28,
            hdr_40_44,
            wal_sig,
            shm_sig,
        )
    except OSError:
        return None


def bind_market_db_token_value(
    conn,
    tok: Optional[tuple],
    *,
    bound_fd: Optional[int] = None,
) -> Optional[tuple]:
    """将已验证的开库文件版本令牌及内核 fd 绑定到当前只读连接实例。"""
    if conn is None or tok is None:
        return None
    with _OPEN_MARKET_DB_TOKENS_LOCK:
        _OPEN_MARKET_DB_TOKENS[id(conn)] = (tok, bound_fd)
    return tok


def bind_market_db_token(
    conn,
    db_path: Optional[str],
    *,
    bound_fd: Optional[int] = None,
) -> Optional[tuple]:
    """基于路径捕获并将只读 market.db 版本令牌绑定到连接。"""
    if conn is None or not db_path:
        return None
    return bind_market_db_token_value(conn, market_db_file_token(db_path), bound_fd=bound_fd)


def get_bound_market_db_entry(conn) -> Optional[tuple[tuple, Optional[int]]]:
    """读取只读连接开库时绑定的 (token, fd) 项；未登记连接返回 None。"""
    if conn is None:
        return None
    with _OPEN_MARKET_DB_TOKENS_LOCK:
        return _OPEN_MARKET_DB_TOKENS.get(id(conn))


def get_bound_market_db_token(conn) -> Optional[tuple]:
    """读取只读连接开库时绑定的文件版本令牌；未登记连接返回 None。"""
    entry = get_bound_market_db_entry(conn)
    return entry[0] if entry is not None else None


def unbind_market_db_token(conn) -> None:
    """关闭连接前移除版本令牌绑定，防止 id(conn) 复用造成串联。"""
    if conn is None:
        return
    with _OPEN_MARKET_DB_TOKENS_LOCK:
        _OPEN_MARKET_DB_TOKENS.pop(id(conn), None)


def open_and_bind_readonly_sqlite(resolved_path: str, *, timeout: float, connect_fn=None):
    """以只读 URI 打开 SQLite，并直接从连接 C 句柄提取且核验真实内核 fd 与文件路径，彻底免疫无关 FD 干扰、:memory: 与 ABA 换库竞态。"""
    open_fn = connect_fn if connect_fn is not None else sqlite3.connect
    conn = open_fn(Path(resolved_path).as_uri() + "?mode=ro", uri=True, timeout=timeout)
    info = _extract_sqlite_conn_fd(conn)
    if info is not None:
        conn_real_path, db_fd, fst, hdr = info
        if conn_real_path == resolved_path:
            tok = market_db_file_token(resolved_path)
            info_after = _extract_sqlite_conn_fd(conn)
            if (
                tok is not None
                and info_after is not None
                and info_after[0] == resolved_path
                and info_after[1] == db_fd
                and (info_after[2].st_dev, info_after[2].st_ino) == (fst.st_dev, fst.st_ino)
                and (tok[0], tok[1], tok[2], tok[3], tok[4], tok[5], tok[6])
                == (resolved_path, fst.st_dev, fst.st_ino, fst.st_size, fst.st_mtime_ns, hdr[24:28], hdr[40:44])
            ):
                bind_market_db_token_value(conn, tok, bound_fd=db_fd)
    return conn


def verify_bound_market_db_connection(conn, *, db_path: Optional[str] = None) -> Optional[tuple]:
    """直接复核只读连接当前底层内核 fd 归属及其物理文件版本；热命中零 SQL 查询。"""
    entry = get_bound_market_db_entry(conn)
    if entry is None:
        return None
    bound_tok, bound_fd = entry
    if bound_fd is None:
        return None
    bound_real_path = bound_tok[0]
    info = _extract_sqlite_conn_fd(conn)
    if info is None:
        return None
    conn_real_path, cur_fd, cur_fst, _ = info
    if (
        conn_real_path != bound_real_path
        or cur_fd != bound_fd
        or (cur_fst.st_dev, cur_fst.st_ino) != (bound_tok[1], bound_tok[2])
    ):
        return None
    if db_path and os.path.realpath(db_path) != bound_real_path:
        return None
    live_tok = market_db_file_token(db_path or bound_real_path)
    if live_tok is None or live_tok != bound_tok:
        return None
    return live_tok + (getattr(conn, "total_changes", 0),)


def _int_env(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= minimum else default
    except ValueError:
        return default


@contextmanager
def get_market_db():
    """Read-only context manager for market.db. Yields None if market.db doesn't exist.

    业务 API 只读行情库；需要写入时使用 get_market_db_rw()。
    WAL 由写入侧（ETL / get_market_db_rw）负责开启。
    """
    try:
        os.stat(MARKET_DB_PATH)
    except (FileNotFoundError, NotADirectoryError):
        yield None
        return
    resolved_path = os.path.realpath(MARKET_DB_PATH)
    conn = open_and_bind_readonly_sqlite(resolved_path, timeout=15, connect_fn=sqlite3.connect)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")  # wait up to 15s before raising lock error
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        cache_kb = _int_env("MARKET_DB_CACHE_KB", 32768, minimum=1024)
        conn.execute(f"PRAGMA cache_size=-{cache_kb}")
        mmap_bytes = _int_env("MARKET_DB_MMAP_BYTES", 268435456, minimum=0)
        if mmap_bytes > 0:
            conn.execute(f"PRAGMA mmap_size={mmap_bytes}")
        yield conn
    finally:
        unbind_market_db_token(conn)
        conn.close()

@contextmanager
def get_market_db_rw():
    """Read-write context manager for market.db, only for legitimate writes. Yields None if missing."""
    if not os.path.exists(MARKET_DB_PATH):
        yield None
        return
    conn = sqlite3.connect(MARKET_DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")   # allow concurrent reads during ETL writes
    conn.execute("PRAGMA busy_timeout=15000") # wait up to 15s before raising lock error
    try:
        yield conn
    finally:
        conn.close()

def pending_restore_path(db_path=None):
    return str(db_path or DB_PATH) + ".restore-pending"


def validate_user_db(path):
    """Reject corrupt, empty, or unrelated SQLite files before accepting a restore."""
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        results = conn.execute("PRAGMA integrity_check").fetchall()
        if results != [("ok",)]:
            raise ValueError("备份数据库完整性检查失败")
        required = {
            "accounts": {"id", "name", "cash_balance"},
            "brokers": {"id", "name"},
            "holdings": {"account_id", "ts_code", "quantity", "cost_price"},
            "transactions": {"account_id", "ts_code", "trans_type", "date"},
            "system_settings": {"key", "value"},
        }
        for table, columns in required.items():
            actual = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if not columns <= actual:
                raise ValueError(f"备份缺少必要的业务表或字段：{table}")
    finally:
        conn.close()


def _preflight_legacy_reference_migration(src_db_path: str, ref_db_path: str = None) -> None:
    """在替换正式 user_data.db 之前，预检待恢复旧库中的公共表是否与当前 reference_data.db 存在同键异值或 NOT NULL 冲突。"""
    dst_path = ref_db_path or REFERENCE_DB_PATH
    init_reference_db(dst_path)
    ucon = sqlite3.connect(Path(src_db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
    rcon = sqlite3.connect(dst_path, timeout=15)
    try:
        u_tables = {
            r[0] for r in ucon.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        present = [t for t in LEGACY_REFERENCE_TABLES if t in u_tables]
        if not present:
            return
        rcon.execute("BEGIN IMMEDIATE")
        try:
            for tbl in present:
                spec = LEGACY_REFERENCE_TABLE_SPECS[tbl]
                keys = spec["keys"]
                skip_cols = set(spec["skip_cols"])
                q_tbl = _quote_ident(tbl)
                src_cnt = ucon.execute(f"SELECT COUNT(*) FROM {q_tbl}").fetchone()[0]
                if src_cnt == 0:
                    continue
                cols = [r[1] for r in ucon.execute(f"PRAGMA table_info({q_tbl})").fetchall()]
                ref_cols = [r[1] for r in rcon.execute(f"PRAGMA table_info({q_tbl})").fetchall()]
                common_cols = [c for c in cols if c in ref_cols and c not in skip_cols]
                missing_keys = [k for k in keys if k not in common_cols]
                if missing_keys:
                    raise RuntimeError(f"待恢复旧库表 {tbl} 缺少业务键列 {missing_keys}，已拒绝应用恢复")
                col_list = ", ".join(_quote_ident(c) for c in common_cols)
                placeholders = ", ".join("?" * len(common_cols))
                cur = ucon.execute(f"SELECT {col_list} FROM {q_tbl}")
                while True:
                    batch = cur.fetchmany(50000)
                    if not batch:
                        break
                    rcon.executemany(
                        f"INSERT OR IGNORE INTO {q_tbl} ({col_list}) VALUES ({placeholders})",
                        batch,
                    )
                _verify_migrated_business_keys(ucon, rcon, tbl, keys, common_cols)
        finally:
            # 预检始终回滚，不改变目标参考库
            rcon.rollback()
    finally:
        rcon.close()
        ucon.close()


def pending_restore_bundle_dir(db_path: str = None) -> str:
    return (db_path or DB_PATH) + ".restore-pending-bundle"


def pending_restore_configs_dir(db_path: str = None) -> str:
    return (db_path or DB_PATH) + ".restore-pending-configs"


def apply_pending_restore():
    """Apply a validated snapshot bundle (user_data.db + staged configs) at startup, before pollers and jobs start.

    Supports both the atomic bundle dir (`*.restore-pending-bundle/`) and legacy single-file `*.restore-pending`.
    DB is restored first; staged configs are applied via same-mount atomic replace with full backup/rollback.
    If preflight conflict check fails, the entire bundle is quarantined intact and startup continues on the live DB.
    """
    import shutil as _shutil
    import tempfile as _tempfile

    bundle_dir = Path(pending_restore_bundle_dir())
    legacy_pending = pending_restore_path()
    legacy_cfg_stage = Path(pending_restore_configs_dir())

    if bundle_dir.is_dir() and (bundle_dir / "user_data.db").is_file():
        pending_db = str(bundle_dir / "user_data.db")
        cfg_root_in_bundle = bundle_dir / "config"
        is_bundle = True
    else:
        # 崩溃恢复：若进程在两次 os.replace 之间被强杀，主 bundle 不存在但 .prev-* 旧包仍在，自动回退识别最新旧包
        prev_candidates = sorted(
            (p for p in bundle_dir.parent.glob(bundle_dir.name + ".prev-*") if p.is_dir() and (p / "user_data.db").is_file()),
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        )
        if prev_candidates:
            bundle_dir = prev_candidates[0]
            pending_db = str(bundle_dir / "user_data.db")
            cfg_root_in_bundle = bundle_dir / "config"
            is_bundle = True
        elif os.path.isfile(legacy_pending):
            pending_db = legacy_pending
            cfg_root_in_bundle = legacy_cfg_stage / "config" if legacy_cfg_stage.is_dir() else None
            is_bundle = False
        else:
            return

    validate_user_db(pending_db)
    # 替换当前 user_data.db 前先预检公共表迁移冲突；若冲突则整包隔离（保留 DB 与配置副本）并继续使用现网库与配置
    try:
        _preflight_legacy_reference_migration(pending_db, REFERENCE_DB_PATH)
    except Exception as exc:
        if is_bundle:
            rejected_bundle = bundle_dir.with_name(bundle_dir.name + ".rejected")
            try:
                if rejected_bundle.exists():
                    _shutil.rmtree(rejected_bundle, ignore_errors=True)
                os.replace(bundle_dir, rejected_bundle)
            except OSError:
                pass
            logger.error("待恢复整包存在参考库迁移冲突，已整包隔离为 %s 并继续使用当前用户库与配置：%s", rejected_bundle, exc)
        else:
            rejected = legacy_pending + ".rejected"
            try:
                os.replace(legacy_pending, rejected)
            except OSError:
                pass
            logger.error("待恢复用户库存在参考库迁移冲突，已隔离为 %s 并继续使用当前用户库：%s", rejected, exc)
        return

    # 1) 先以排他锁恢复用户库（SQLite backup 原子替换主库页）
    dst = sqlite3.connect(DB_PATH, timeout=15)
    try:
        dst.execute("PRAGMA locking_mode=EXCLUSIVE")
        dst.execute("BEGIN EXCLUSIVE")
        dst.rollback()
        src = sqlite3.connect(Path(pending_db).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            src.backup(dst)
        finally:
            src.close()
    finally:
        dst.close()

    # 2) 再将同批次暂存配置同挂载点原子写入目标目录（失败时全部回滚，且保留 bundle 供重试）
    cfg_replaced = []
    if cfg_root_in_bundle and cfg_root_in_bundle.is_dir():
        from web.backend.config import PROJECT_ROOT as _PROJ_ROOT
        proj_root = Path(_PROJ_ROOT).resolve()
        config_root = (proj_root / "config").resolve()
        try:
            for src_file in sorted(cfg_root_in_bundle.rglob("*")):
                if not src_file.is_file() or src_file.is_symlink():
                    continue
                rel = src_file.relative_to(bundle_dir if is_bundle else legacy_cfg_stage)
                dest = (proj_root / rel).resolve()
                if config_root not in dest.parents:
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                fd_t, tmp_in_dest = _tempfile.mkstemp(suffix=".cfg-apply", dir=str(dest.parent))
                os.close(fd_t)
                try:
                    _shutil.copy2(src_file, tmp_in_dest)
                    bak_path = None
                    if dest.exists():
                        fd_b, bak_path = _tempfile.mkstemp(suffix=".cfg-bak", dir=str(dest.parent))
                        os.close(fd_b)
                        _shutil.copy2(dest, bak_path)
                    os.replace(tmp_in_dest, dest)
                    cfg_replaced.append((dest, bak_path))
                except Exception:
                    if os.path.exists(tmp_in_dest):
                        os.unlink(tmp_in_dest)
                    raise
        except Exception:
            for dest_p, bak_p in reversed(cfg_replaced):
                try:
                    if bak_p and os.path.exists(bak_p):
                        os.replace(bak_p, dest_p)
                    elif dest_p.exists():
                        dest_p.unlink()
                except OSError:
                    pass
            raise

    # 3) 仅在用户库与配置全部成功后清理备份与整包暂存目录
    for _, bak_p in cfg_replaced:
        if bak_p and os.path.exists(bak_p):
            try:
                os.unlink(bak_p)
            except OSError:
                pass
    if is_bundle:
        # 必须先严格清理（或移出扫描范围）所有已被本次新包取代的 .prev-* 旧包，确认不存在后再删除主 bundle；
        # 若任一旧包清理失败则保留主 bundle 并记错，杜绝下次重启误把旧包重新应用。
        base_bundle_name = Path(pending_restore_bundle_dir()).name
        stale_cleanup_failed = False
        for stale_prev in bundle_dir.parent.glob(base_bundle_name + ".prev-*"):
            if stale_prev != bundle_dir:
                try:
                    _shutil.rmtree(stale_prev)
                except OSError as exc:
                    stale_cleanup_failed = True
                    logger.error("清理被取代的旧待恢复包失败（保留主 bundle 防止回退）：%s: %s", stale_prev, exc)
        if not stale_cleanup_failed:
            _shutil.rmtree(bundle_dir, ignore_errors=True)
    else:
        os.unlink(legacy_pending)
        if legacy_cfg_stage.exists():
            _shutil.rmtree(legacy_cfg_stage, ignore_errors=True)
    logger.info("已在启动阶段整包恢复用户数据库与配置：%s", DB_PATH)


def backfill_stock_cost_baselines(c):
    """确保独立账本基线表 stock_cost_baselines 存在，并仅从每个 (account_id, ts_code) 最终保留的最新归档行（MAX(id)）幂等回填非零基线。"""
    c.execute('''
        CREATE TABLE IF NOT EXISTS stock_cost_baselines (
            account_id TEXT NOT NULL,
            ts_code TEXT NOT NULL,
            baseline_qty INTEGER NOT NULL DEFAULT 0,
            baseline_cost REAL NOT NULL DEFAULT 0.0,
            snapshot_as_of TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (account_id, ts_code)
        )
    ''')
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "archived_holdings" not in tables:
        return
    cols = {r[1] for r in c.execute("PRAGMA table_info(archived_holdings)").fetchall()}
    if "baseline_cost" not in cols and "baseline_qty" not in cols:
        return
    bq_expr = "COALESCE(baseline_qty, 0)" if "baseline_qty" in cols else "0"
    bc_expr = "COALESCE(baseline_cost, 0.0)" if "baseline_cost" in cols else "0.0"
    manual_where = " AND COALESCE(is_manual, 0) != 1" if "is_manual" in cols else ""
    c.execute(f'''
        INSERT OR IGNORE INTO stock_cost_baselines (account_id, ts_code, baseline_qty, baseline_cost, updated_at)
        SELECT account_id, ts_code, {bq_expr}, {bc_expr}, COALESCE(archived_at, '')
        FROM archived_holdings
        WHERE id IN (
            SELECT MAX(id) FROM archived_holdings GROUP BY account_id, ts_code
        )
          {manual_where}
          AND ({bq_expr} != 0 OR ABS({bc_expr}) > 1e-6)
    ''')


def ensure_repo_trades_schema(c) -> None:
    """确保 repo_trades 表存在且已放宽跨月同号约束并包含 return_trade_no 列（单事务原子迁移，保留 sqlite_sequence 高水位）。"""
    conn = c.connection
    own_tx = not conn.in_transaction
    orig_iso = conn.isolation_level
    if own_tx:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
    try:
        c.execute('''
        CREATE TABLE IF NOT EXISTS repo_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT NOT NULL,
            ts_code TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            trade_no TEXT NOT NULL,
            return_trade_no TEXT DEFAULT '',
            order_no TEXT DEFAULT '',
            quantity INTEGER NOT NULL DEFAULT 0,
            principal REAL NOT NULL DEFAULT 0.0,
            rate REAL NOT NULL DEFAULT 0.0,
            buy_date TEXT,
            buy_fee REAL NOT NULL DEFAULT 0.0,
            buy_fund REAL,
            return_date TEXT,
            return_amount REAL,
            gross_interest REAL NOT NULL DEFAULT 0.0,
            net_profit REAL NOT NULL DEFAULT 0.0,
            status TEXT NOT NULL DEFAULT 'OPEN',
            created_at TEXT,
            updated_at TEXT
        )
        ''')
        row = c.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='repo_trades'"
        ).fetchone()
        cols = {r[1] for r in c.execute("PRAGMA table_info(repo_trades)").fetchall()}
        table_sql = (row[0] if row else "") or ""
        if "UNIQUE" in table_sql.upper() or "return_trade_no" not in cols:
            old_seq = 0
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'").fetchone():
                r_seq = c.execute("SELECT seq FROM sqlite_sequence WHERE name = 'repo_trades'").fetchone()
                if r_seq:
                    old_seq = int(r_seq[0] or 0)
            max_id_row = c.execute("SELECT COALESCE(MAX(id), 0) FROM repo_trades").fetchone()
            target_seq = max(old_seq, int(max_id_row[0] or 0))

            c.execute("DROP TABLE IF EXISTS repo_trades_new")
            c.execute('''
            CREATE TABLE repo_trades_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL,
                ts_code TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                trade_no TEXT NOT NULL,
                return_trade_no TEXT DEFAULT '',
                order_no TEXT DEFAULT '',
                quantity INTEGER NOT NULL DEFAULT 0,
                principal REAL NOT NULL DEFAULT 0.0,
                rate REAL NOT NULL DEFAULT 0.0,
                buy_date TEXT,
                buy_fee REAL NOT NULL DEFAULT 0.0,
                buy_fund REAL,
                return_date TEXT,
                return_amount REAL,
                gross_interest REAL NOT NULL DEFAULT 0.0,
                net_profit REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL DEFAULT 'OPEN',
                created_at TEXT,
                updated_at TEXT
            )
            ''')
            if "return_trade_no" in cols:
                ret_tno_expr = "COALESCE(return_trade_no, '')"
            else:
                ret_tno_expr = "CASE WHEN status IN ('CLOSED', 'PENDING_BUY') THEN trade_no ELSE '' END"
            c.execute(f'''
            INSERT INTO repo_trades_new (
                id, account_id, ts_code, name, trade_no, return_trade_no, order_no,
                quantity, principal, rate, buy_date, buy_fee, buy_fund,
                return_date, return_amount, gross_interest, net_profit,
                status, created_at, updated_at
            )
            SELECT
                id, account_id, ts_code, name, trade_no, {ret_tno_expr}, order_no,
                quantity, principal, rate, buy_date, buy_fee, buy_fund,
                return_date, return_amount, gross_interest, net_profit,
                status, created_at, updated_at
            FROM repo_trades
            ''')
            c.execute("DROP TABLE repo_trades")
            c.execute("ALTER TABLE repo_trades_new RENAME TO repo_trades")
            if target_seq > 0 and c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'").fetchone():
                c.execute("DELETE FROM sqlite_sequence WHERE name = 'repo_trades'")
                c.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('repo_trades', ?)", (target_seq,))
        c.execute("CREATE INDEX IF NOT EXISTS idx_repo_trades_account_status ON repo_trades(account_id, status)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_repo_trades_lookup ON repo_trades(account_id, ts_code, trade_no)")
        if own_tx:
            conn.execute("COMMIT")
    except Exception:
        if own_tx and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        if own_tx:
            conn.isolation_level = orig_iso


def ensure_ipo_debits_schema(c) -> None:
    """确保 ipo_debits 持久化新股/转债认购扣款表及索引存在（幂等）。"""
    c.execute('''
    CREATE TABLE IF NOT EXISTS ipo_debits (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id TEXT NOT NULL,
        debit_date TEXT NOT NULL,
        raw_code TEXT NOT NULL DEFAULT '',
        name TEXT NOT NULL DEFAULT '',
        quantity INTEGER NOT NULL DEFAULT 0,
        amount REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'OPEN',
        matched_tx_id INTEGER,
        created_at TEXT,
        updated_at TEXT
    )
    ''')
    c.execute("CREATE INDEX IF NOT EXISTS idx_ipo_debits_account_status ON ipo_debits(account_id, status)")


def ensure_fund_sub_links_schema(c) -> None:
    """确保 fund_sub_links 基金申购-转入到账核销表及索引存在（幂等）。"""
    c.execute('''
    CREATE TABLE IF NOT EXISTS fund_sub_links (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id TEXT NOT NULL,
        sub_tx_id INTEGER NOT NULL,
        xfer_date TEXT NOT NULL,
        ts_code TEXT NOT NULL,
        quantity INTEGER NOT NULL,
        created_at TEXT,
        UNIQUE(account_id, sub_tx_id)
    )
    ''')
    c.execute("CREATE INDEX IF NOT EXISTS idx_fund_sub_links_acc_code ON fund_sub_links(account_id, ts_code, xfer_date)")


def init_db():
    apply_pending_restore()
    with get_db() as conn:
        _create_tables(conn)

def _create_tables(conn):
    c = conn.cursor()
    
    # 1. Brokers Table (券商信息)
    c.execute('''
    CREATE TABLE IF NOT EXISTS brokers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        commission_rate REAL DEFAULT 0.0003,
        min_commission REAL DEFAULT 5.0,
        stamp_tax_rate REAL DEFAULT 0.001,
        transfer_fee_rate REAL DEFAULT 0.00002,
        created_at TEXT
    )
    ''')
    
    # 2. Accounts Table (账户表 - 扩展现有accounts.json逻辑到DB)
    # Note: 现有账户存在 data/accounts/accounts.json 中，后续可迁移到此表
    c.execute('''
    CREATE TABLE IF NOT EXISTS accounts (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        broker_id INTEGER,
        remarks TEXT,
        cash_balance REAL DEFAULT 0.0,
        reserve_cash REAL DEFAULT 0.0,
        show_in_header INTEGER NOT NULL DEFAULT 1,
        display_order INTEGER,
        migrated INTEGER DEFAULT 0,
        created_at TEXT,
        FOREIGN KEY (broker_id) REFERENCES brokers(id)
    )
    ''')
    
    # 2b. Transaction Idempotency Table (防止交易提交超时重试/并发重复扣款)
    c.execute('''
    CREATE TABLE IF NOT EXISTS transaction_idempotency (
        account_id TEXT NOT NULL,
        client_request_id TEXT NOT NULL,
        request_hash TEXT NOT NULL DEFAULT '',
        response_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (account_id, client_request_id)
    )
    ''')

    # 2c. Screenshot Import Preview Session Progress (记录同一预览会话已提交行及对应交易 ID，部分失败重试绝不误吞拆单)
    c.execute('''
    CREATE TABLE IF NOT EXISTS screenshot_import_progress (
        account_id TEXT NOT NULL,
        preview_id TEXT NOT NULL,
        row_key TEXT NOT NULL,
        transaction_id INTEGER,
        status TEXT NOT NULL,
        item_sig TEXT DEFAULT '',
        preview_sig TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        PRIMARY KEY (account_id, preview_id, row_key)
    )
    ''')

    # 2d. Capital Flow Idempotency Table (防止资金流水提交超时重试/并发重复入账)
    c.execute('''
    CREATE TABLE IF NOT EXISTS capital_flow_idempotency (
        account_id TEXT NOT NULL,
        client_request_id TEXT NOT NULL,
        request_hash TEXT NOT NULL DEFAULT '',
        response_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (account_id, client_request_id)
    )
    ''')

    # 3. Holdings Table (Real-time snapshot)
    # This replaces the need for Excel files. 
    # 'account_id' allows multi-account support in one DB.
    c.execute('''
    CREATE TABLE IF NOT EXISTS holdings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id TEXT NOT NULL,
        ts_code TEXT NOT NULL,
        name TEXT,
        quantity INTEGER NOT NULL DEFAULT 0,
        cost_price REAL NOT NULL DEFAULT 0.0,
        total_cost REAL NOT NULL DEFAULT 0.0,
        buy_pb REAL DEFAULT 0.0,   -- PB at first-buy time; used by from_buy_pb sell bucketing
        snapshot_as_of TEXT,       -- Latched snapshot boundary date (YYYY-MM-DD or 'UNKNOWN')
        created_at TEXT,
        updated_at TEXT,
        UNIQUE(account_id, ts_code)
    )
    ''')
    
    # 4. Transactions Table (History)
    # Records every action: Buy, Sell, Dividend, Split
    c.execute('''
    CREATE TABLE IF NOT EXISTS transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id TEXT NOT NULL,
        ts_code TEXT NOT NULL,
        name TEXT,
        trans_type TEXT NOT NULL, -- 'BUY', 'SELL', 'DIVIDEND', 'SPLIT'
        price REAL NOT NULL, -- Price per share or Dividend amount
        amount INTEGER NOT NULL, -- Quantity (negative for SELL, signed for SPLIT)
        total_amt REAL NOT NULL, -- Total Money in CNY
        fee REAL DEFAULT 0.0, -- Commission fee
        stamp_tax REAL DEFAULT 0.0, -- Stamp tax
        date TEXT NOT NULL, -- YYYY-MM-DD
        remarks TEXT,
        price_currency TEXT, -- 'CNY' / 'HKD'
        fx_rate REAL, -- Applied FX rate to CNY
        pair_tag TEXT, -- Immutable 1-to-1 transfer pair link (XFER_IN)
        inherited_cost REAL DEFAULT 0.0, -- Persisted merger cost transfer (+ on new stock, - on old stock)
        merge_peer_id INTEGER, -- Persisted 1-to-1 merger peer transaction id
        merger_unpaired INTEGER DEFAULT 0, -- 1 if explicitly force-unpaired by user (never re-auto-pair)
        source_seq INTEGER, -- Persisted source order within same date for deterministic replay
        is_unbooked INTEGER DEFAULT 0, -- 1 if skipped during replay (unbacked legacy SELL/RIGHTS/SPLIT)
        share_basis INTEGER, -- Verified ex-dividend share basis for DIVIDEND/DIVIDEND_TAX (decoupled from synthetic amount=1)
        source_version INTEGER DEFAULT 0, -- 0=legacy(afb6aa0 or raw insert), 2=Wave 2 normalized write
        orig_sig TEXT, -- Immutable canonical broker fill signature at import time (never overwritten by PUT)
        buy_pb REAL, -- Optional PB recorded at BUY time for deterministic cycle replay on backdated trades
        fee_source TEXT DEFAULT 'confirmed', -- 'estimated' | 'confirmed'
        est_fee REAL, -- Preserved estimated commission/transfer fee before broker reconciliation
        est_stamp_tax REAL, -- Preserved estimated stamp tax before broker reconciliation
        created_at TEXT
    )
    ''')
    
    # 5. Capital Flows Table (资金转入/转出记录)
    c.execute('''
    CREATE TABLE IF NOT EXISTS capital_flows (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id TEXT NOT NULL,
        flow_type TEXT NOT NULL, -- 'DEPOSIT'(转入) / 'WITHDRAW'(转出)
        amount REAL NOT NULL,
        date TEXT NOT NULL, -- YYYY-MM-DD
        remarks TEXT,
        reserve_cash_delta REAL DEFAULT 0.0, -- 本笔流水同步导致的场外备用金实际变动额（删除时精确冲销）
        pair_tag TEXT, -- Immutable 1-to-1 transfer pair link (XFER_IN)
        created_at TEXT
    )
    ''')

    # 5b. Reverse Repo Trades Table (逆回购配对收益表)
    ensure_repo_trades_schema(c)

    # 5c. IPO Subscription Debits Table (新股/转债认购扣款持久化表)
    ensure_ipo_debits_schema(c)

    # 5d. Fund Subscription Transfer Arrival Links Table (基金申购-跨日股份转入去重关联表)
    ensure_fund_sub_links_schema(c)
    
    # 6. Archived Holdings Table (已清仓股票归档)
    c.execute('''
    CREATE TABLE IF NOT EXISTS archived_holdings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id TEXT NOT NULL,
        ts_code TEXT NOT NULL,
        stock_name TEXT,
        total_buy_amount REAL DEFAULT 0, -- Cumulative buy amount
        total_sell_amount REAL DEFAULT 0, -- Cumulative sell amount
        total_dividend REAL DEFAULT 0, -- Cumulative dividend received
        total_profit REAL DEFAULT 0, -- Final P&L
        profit_pct REAL DEFAULT 0, -- P&L percentage
        total_fees REAL DEFAULT 0, -- Total fees paid
        first_buy_date TEXT, -- First buy date
        last_sell_date TEXT, -- Last sell date
        last_closed_date TEXT, -- Actual clearing event date (SELL / negative SPLIT / MERGE_OUT)
        last_closed_tx_id INTEGER, -- Actual clearing transaction id when cleared by booked tx
        baseline_cost REAL DEFAULT 0.0, -- Persisted snapshot/manual baseline cost adjustment
        baseline_qty INTEGER DEFAULT 0, -- Persisted snapshot baseline shares for multi-round import replay
        is_manual INTEGER DEFAULT 0, -- 1 = user-created/edited manual display archive (never overwrites ledger baseline)
        archived_at TEXT,
        FOREIGN KEY (account_id) REFERENCES accounts(id),
        UNIQUE(account_id, ts_code)  -- 防止同一账户同一股票重复归档
    )
    ''')

    # 6b. Stock Cost Baselines Table (独立于展示归档的账本级底仓/手工成本基线，删除展示归档不丢失基线)
    c.execute('''
    CREATE TABLE IF NOT EXISTS stock_cost_baselines (
        account_id TEXT NOT NULL,
        ts_code TEXT NOT NULL,
        baseline_qty INTEGER NOT NULL DEFAULT 0,
        baseline_cost REAL NOT NULL DEFAULT 0.0,
        snapshot_as_of TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (account_id, ts_code)
    )
    ''')
    
    # NOTE: market_monthly table has been migrated to market.db (see market.py)
    
    # 8. System Settings Table (系统设置表)
    c.execute('''
    CREATE TABLE IF NOT EXISTS system_settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        description TEXT,
        updated_at TEXT
    )
    ''')

    # 8b/8c (fx_rates, industry_valuation_daily/summary) 已迁至 reference_data.db，由 init_reference_db() 维护

    # 9. Stock Pool Table (大数优选池)
    c.execute('''
    CREATE TABLE IF NOT EXISTS stock_pool (
        ts_code TEXT PRIMARY KEY,
        name TEXT,
        industry TEXT,
        pb REAL,
        pe REAL,
        anchor_pb REAL,
        anchor_pe REAL,
        score REAL, -- win_prob * 100
        pb_score REAL,
        pe_score REAL,
        dist_score REAL,
        low_252d REAL,
        valuation_date TEXT,
        valuation_signature TEXT,
        scoring_config_hash TEXT,
        updated_at TEXT
    )
    ''')

    # 10. Asset History (净值曲线)
    c.execute('''
    CREATE TABLE IF NOT EXISTS asset_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        date TEXT NOT NULL, -- YYYY-MM-DD
        account_id TEXT NOT NULL,
        total_assets REAL NOT NULL, -- 总资产 = 持仓市值 + 现金
        total_market_value REAL NOT NULL, -- 持仓市值
        cash_balance REAL NOT NULL, -- 现金余额
        total_profit REAL, -- 当日累计盈亏 (简单记录)
        updated_at TEXT,
        UNIQUE(date, account_id)
    )
    ''')

    # 11. Stock Industry Table (行业分类持久化 — 由 sync_industry 写入)
    c.execute('''
    CREATE TABLE IF NOT EXISTS stock_industry (
        ts_code TEXT PRIMARY KEY,
        name TEXT,
        tdx_l1 TEXT,
        tdx_l2 TEXT,
        tdx_l3 TEXT,
        anchor_industry TEXT,
        list_date TEXT,
        synced_at TEXT,
        name_initials TEXT DEFAULT ''
    )
    ''')
    # NOTE: name_initials 列的迁移逻辑已移到 migrate.py 的 migrate_stock_industry_columns()

    # 11b/11c (hk_stocks, ipo_calendar) 已迁至 reference_data.db，由 init_reference_db() 维护

    # 12. Risk Flags Table (风险标记 — 三负 + 一重大)
    c.execute('''
    CREATE TABLE IF NOT EXISTS risk_flags (
        ts_code TEXT PRIMARY KEY,
        name TEXT,
        industry TEXT,
        debt_ratio_pct REAL,             -- 资产负债率 (%)
        industry_debt_median REAL,       -- 行业负债率中位数 (%)
        ok_debt INTEGER DEFAULT 1,       -- 1=通过(低于行业中位数), 0=不通过
        goodwill_intangibles_pct REAL,   -- (商誉+无形资产)/总资产 (%)
        ok_goodwill INTEGER DEFAULT 1,   -- 1=通过(<30%), 0=不通过
        controller_pledge_pct REAL,      -- 控股股东质押比例 (%)
        ok_pledge INTEGER DEFAULT 1,     -- 1=通过(<30%), 0=不通过
        is_st INTEGER DEFAULT 0,         -- 1=ST/退市
        has_major_event INTEGER DEFAULT 0, -- 1=有重大负面事项
        major_event_text TEXT DEFAULT '', -- 重大负面事项摘要/公告文本（供关键词过滤）
        risk_level TEXT DEFAULT 'low',   -- low/medium/high
        negative_count INTEGER DEFAULT 0, -- 触发的负面条件数
        updated_at TEXT
    )
    ''')

    # 13. Strategies Table (策略定义)
    c.execute('''
    CREATE TABLE IF NOT EXISTS strategies (
        id          TEXT PRIMARY KEY,
        name        TEXT NOT NULL,
        description TEXT,
        strategy_type TEXT DEFAULT 'value_accumulation',
        selector_type TEXT DEFAULT 'scoring',
        allocator_type TEXT DEFAULT 'dashu_positioning',
        status      TEXT DEFAULT 'active',
        config_path TEXT,
        created_at  TEXT,
        updated_at  TEXT
    )
    ''')

    # 14. Strategy Runs Table (策略运行记录)
    c.execute('''
    CREATE TABLE IF NOT EXISTS strategy_runs (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        strategy_id TEXT NOT NULL,
        account_id  TEXT,
        run_date    TEXT NOT NULL,
        run_type    TEXT DEFAULT 'daily',
        signal_count INTEGER DEFAULT 0,
        decision_count INTEGER DEFAULT 0,
        status      TEXT DEFAULT 'completed',
        error_msg   TEXT,
        meta_json   TEXT,
        created_at  TEXT,
        FOREIGN KEY (strategy_id) REFERENCES strategies(id)
    )
    ''')

    # 15. Strategy Signals Table (策略信号 — 候选资格)
    c.execute('''
    CREATE TABLE IF NOT EXISTS strategy_signals (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id      INTEGER NOT NULL,
        strategy_id TEXT NOT NULL,
        account_id  TEXT,
        run_date    TEXT NOT NULL,
        ts_code     TEXT NOT NULL,
        name        TEXT,
        industry    TEXT,
        signal      TEXT NOT NULL,
        score       REAL,
        pb          REAL,
        pe_ttm      REAL,
        pb_anchor   REAL,
        pb_ratio    REAL,
        rise_from_1y_low_pct REAL,
        reason_code TEXT,
        reason_text TEXT,
        explain_json TEXT,
        created_at  TEXT,
        FOREIGN KEY (run_id) REFERENCES strategy_runs(id)
    )
    ''')

    # 16. Strategy Decisions Table (策略决策 — 最终操作建议)
    c.execute('''
    CREATE TABLE IF NOT EXISTS strategy_decisions (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id      INTEGER NOT NULL,
        strategy_id TEXT NOT NULL,
        account_id  TEXT,
        run_date    TEXT NOT NULL,
        ts_code     TEXT NOT NULL,
        name        TEXT,
        industry    TEXT,
        action      TEXT NOT NULL,
        quantity    INTEGER DEFAULT 0,
        reason_code TEXT,
        reason_text TEXT,
        blocked_by  TEXT,
        current_price REAL,
        target_amount REAL,
        industry_position_pct REAL,
        total_position_pct REAL,
        explain_json TEXT,
        priority    INTEGER DEFAULT 0,
        status      TEXT DEFAULT 'pending',
        updated_at  TEXT,
        created_at  TEXT,
        FOREIGN KEY (run_id) REFERENCES strategy_runs(id)
    )
    ''')

    # 17. Backtests Table (回测任务)
    c.execute('''
    CREATE TABLE IF NOT EXISTS backtests (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        strategy_id TEXT NOT NULL,
        name        TEXT,
        start_date  TEXT NOT NULL,
        end_date    TEXT NOT NULL,
        init_cash   REAL DEFAULT 1000000,
        status      TEXT DEFAULT 'pending',
        result_json TEXT,
        params_json TEXT,
        progress    INTEGER DEFAULT 0,
        progress_msg TEXT,
        created_at  TEXT,
        FOREIGN KEY (strategy_id) REFERENCES strategies(id)
    )
    ''')

    # 18. Backtest Positions Table (回测持仓快照)
    c.execute('''
    CREATE TABLE IF NOT EXISTS backtest_positions (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        backtest_id INTEGER NOT NULL,
        date        TEXT NOT NULL,
        ts_code     TEXT NOT NULL,
        name        TEXT,
        industry    TEXT,
        quantity    INTEGER DEFAULT 0,
        avg_cost    REAL DEFAULT 0,
        market_value REAL DEFAULT 0,
        batch_count INTEGER DEFAULT 0,
        FOREIGN KEY (backtest_id) REFERENCES backtests(id)
    )
    ''')

    # 19. Backtest NAV Table (回测净值曲线)
    c.execute('''
    CREATE TABLE IF NOT EXISTS backtest_nav (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        backtest_id  INTEGER NOT NULL,
        date         TEXT NOT NULL,
        total_nav    REAL,
        cash         REAL,
        market_value REAL,
        position_pct REAL,
        holding_count INTEGER DEFAULT 0,
        benchmark_nav REAL,
        market_pb    REAL,
        drawdown_pct REAL,
        FOREIGN KEY (backtest_id) REFERENCES backtests(id)
    )
    ''')

    # 20. Backtest Trades Table (回测交易记录)
    c.execute('''
    CREATE TABLE IF NOT EXISTS backtest_trades (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        backtest_id  INTEGER NOT NULL,
        date         TEXT NOT NULL,
        ts_code      TEXT NOT NULL,
        name         TEXT,
        industry     TEXT,
        action       TEXT NOT NULL,
        quantity     INTEGER NOT NULL,
        price        REAL,
        amount       REAL,
        commission   REAL DEFAULT 0,
        stamp_tax    REAL DEFAULT 0,
        reason_text  TEXT,
        FOREIGN KEY (backtest_id) REFERENCES backtests(id)
    )
    ''')

    c.execute('CREATE INDEX IF NOT EXISTS idx_strategy_runs_lookup ON strategy_runs(strategy_id, account_id, created_at)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_strategy_signals_run ON strategy_signals(run_id)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_strategy_decisions_run ON strategy_decisions(run_id)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_backtest_nav_lookup ON backtest_nav(backtest_id, date)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_backtest_trades_lookup ON backtest_trades(backtest_id, date)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_backtest_positions_lookup ON backtest_positions(backtest_id, date)')

    # 21. T-Trading Items Table (做T观察清单)
    # trade_side: 'BUY' = 买入分析, 'SELL' = 卖出分析
    # buy_price/buy_quantity/buy_date: 通用存储列，SELL 场景下存卖出价/量/日期
    c.execute('''
    CREATE TABLE IF NOT EXISTS t_trading_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id TEXT NOT NULL,
        transaction_id INTEGER NOT NULL,
        ts_code TEXT NOT NULL,
        name TEXT,
        buy_price REAL NOT NULL,
        buy_quantity INTEGER NOT NULL,
        buy_date TEXT NOT NULL,
        trade_side TEXT NOT NULL DEFAULT 'BUY',
        removed_at TEXT DEFAULT NULL,
        created_at TEXT,
        UNIQUE(account_id, transaction_id, trade_side)
    )
    ''')

    # 23. Watchlist Stocks Table (自选股跟踪)
    c.execute('''
    CREATE TABLE IF NOT EXISTS watchlist_stocks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_code TEXT NOT NULL,
        name TEXT,
        added_price REAL,
        added_price_time TEXT,
        added_price_source TEXT,
        added_date TEXT NOT NULL,
        added_at TEXT,
        note TEXT DEFAULT '',
        tags TEXT DEFAULT '',
        sort_order INTEGER DEFAULT 0,
        removed_at TEXT DEFAULT NULL,
        created_at TEXT,
        UNIQUE(ts_code)
    )
    ''')

    # 24/26 (drip_sync_progress, reference_price_cache) 已迁至 reference_data.db，由 init_reference_db() 维护

    # 25. AI Briefings Table (历史表，保留兼容)
    c.execute('''
    CREATE TABLE IF NOT EXISTS ai_briefings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id TEXT NOT NULL,
        run_date TEXT NOT NULL,
        ts_code TEXT NOT NULL,
        name TEXT,
        content TEXT,
        status TEXT DEFAULT 'pending',
        error_msg TEXT,
        duration_sec REAL,
        created_at TEXT,
        UNIQUE(run_date, ts_code)
    )
    ''')
    c.execute("CREATE INDEX IF NOT EXISTS idx_ai_briefings_run_date ON ai_briefings(run_date)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_ai_briefings_batch_id ON ai_briefings(batch_id)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_ai_briefings_created_at ON ai_briefings(created_at)")

    # 27. Asset History Reconstruct Cache (资产曲线重建持久化缓存 — 随交易/资金/行情版本自动失效)
    c.execute('''
    CREATE TABLE IF NOT EXISTS asset_history_cache (
        account_id TEXT NOT NULL,
        days INTEGER NOT NULL,
        state_key TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (account_id, days)
    )
    ''')

    # Insert default strategy: 大数投资
    strategy_now = sh_timestamp_str()
    c.execute('''
        INSERT OR IGNORE INTO strategies (id, name, description, strategy_type, selector_type, allocator_type, status, config_path, created_at, updated_at)
        VALUES ('dashu_v1', '大数投资', '基于PB/PE低估值的组合投资策略，分批建仓，从一年低点计算减仓', 'value_accumulation', 'scoring', 'dashu_positioning', 'active', 'config/strategies/dashu_v1.yaml', ?, ?)
    ''', (strategy_now, strategy_now))

    # Insert default settings if not exist
    default_settings = [
        ('pb_bottom', '1.0', 'PB底部值 (对应最大仓位)'),
        ('pb_average', '2.5', '市场平均PB (对应0%仓位)'),
        ('max_position', '0.95', '最大仓位比例 (保留5%现金)'),
        ('theme', 'dark', '主题: light/dark/system'),
        ('font_size', 'normal', '字体大小: normal/large'),
        ('tushare_token', '', 'Tushare API Token'),
        ('etl_source', 'akshare', '数据入库数据源: tushare/akshare/baostock'),
        ('industry_source', 'pytdx3', '行业分类数据源: pytdx3/excel'),
        ('drip_sync_enabled', '1', '持续滴灌：是否启用 (1=启用, 0=禁用)'),
        ('drip_sync_batch_size', '40', '持续滴灌：每批处理股票数'),
        ('drip_sync_interval_min', '8', '持续滴灌：每批间隔分钟数'),
        ('system_timezone', 'Asia/Shanghai', '系统时区（影响定时任务触发时间）'),
        ('screenshot_keywords', '{"BUY":["买入","证券买入"],"SELL":["卖出","证券卖出"],"DIVIDEND":["利息入账","红利入账","红利派息","股息"],"SPLIT":["送股到账","送股"],"RIGHTS":["配股缴款","配股"],"DIVIDEND_TAX":["红利税","利息税","红利差异税"],"IGNORE":["证券转银行","银行转证券"]}', '截图识别关键词映射（JSON）'),
    ]
    
    for key, value, desc in default_settings:
        c.execute('''
            INSERT OR IGNORE INTO system_settings (key, value, description, updated_at)
            VALUES (?, ?, ?, ?)
        ''', (key, value, desc, sh_timestamp_str()))
    
    # Wave 2 增量列迁移（兼容已有旧库）
    for _tbl, _col, _ddl in (
        ("transactions", "price_currency", "TEXT"),
        ("transactions", "fx_rate", "REAL"),
        ("transactions", "pair_tag", "TEXT"),
        ("transactions", "inherited_cost", "REAL DEFAULT 0.0"),
        ("transactions", "merge_peer_id", "INTEGER"),
        ("transactions", "merger_unpaired", "INTEGER DEFAULT 0"),
        ("transactions", "source_seq", "INTEGER"),
        ("transactions", "is_unbooked", "INTEGER DEFAULT 0"),
        ("transactions", "share_basis", "INTEGER"),
        ("transactions", "source_version", "INTEGER DEFAULT 0"),
        ("transactions", "orig_sig", "TEXT"),
        ("capital_flows", "pair_tag", "TEXT"),
        ("archived_holdings", "baseline_cost", "REAL DEFAULT 0.0"),
        ("archived_holdings", "baseline_qty", "INTEGER DEFAULT 0"),
        # 存量旧归档升级补列时标为 -1（来源未知），区分新版系统归档 (0) 与手工展示归档 (1)
        ("archived_holdings", "is_manual", "INTEGER DEFAULT -1"),
        ("archived_holdings", "last_closed_date", "TEXT"),
        ("archived_holdings", "last_closed_tx_id", "INTEGER"),
        ("holdings", "snapshot_as_of", "TEXT"),
        ("stock_cost_baselines", "snapshot_as_of", "TEXT"),
        ("screenshot_import_progress", "item_sig", "TEXT DEFAULT ''"),
        ("screenshot_import_progress", "preview_sig", "TEXT DEFAULT ''"),
        ("accounts", "show_in_header", "INTEGER NOT NULL DEFAULT 1"),
        ("accounts", "display_order", "INTEGER"),
    ):
        _cols = {r[1] for r in c.execute(f"PRAGMA table_info({_tbl})").fetchall()}
        if _col not in _cols:
            c.execute(f"ALTER TABLE {_tbl} ADD COLUMN {_col} {_ddl}")

    # 原始导入签名查询索引（供券商 CSV 重导 Pass 1b 写锁内快速点查/批量查，杜绝大表全表扫描）
    c.execute(
        "CREATE INDEX IF NOT EXISTS idx_transactions_account_orig_sig "
        "ON transactions(account_id, orig_sig)"
    )

    # 仅从每个 (account_id, ts_code) 最终保留的最新归档行（MAX(id)）幂等回填非零基线，避免旧重复行污染独立账本表
    backfill_stock_cost_baselines(c)

    # 迁移存量 1-对-1 [XFER:<tag>] 备注配对到不可编辑的 pair_tag 列（仅当两侧均唯一时配对）
    import re as _mig_re
    from collections import defaultdict as _mig_defaultdict
    _legacy_tx_pairs = c.execute(
        "SELECT id, account_id, remarks FROM transactions WHERE pair_tag IS NULL AND remarks LIKE '%[XFER:%'"
    ).fetchall()
    _xfer_tx_groups = _mig_defaultdict(list)
    for _ltx in _legacy_tx_pairs:
        _m = _mig_re.search(r"\[XFER:([A-Za-z0-9_-]{4,64})\]", str(_ltx[2] or ""))
        if _m:
            _xfer_tx_groups[(_ltx[1], _m.group(1))].append(_ltx[0])
    for (_acc, _raw_tag), _tx_ids in _xfer_tx_groups.items():
        if len(_tx_ids) != 1:
            continue
        _cfs = c.execute(
            "SELECT id FROM capital_flows WHERE account_id = ? AND pair_tag IS NULL AND remarks LIKE ?",
            (_acc, f"%[XFER:{_raw_tag}]%"),
        ).fetchall()
        if len(_cfs) == 1:
            _tag = f"legacy-{_raw_tag}"
            c.execute("UPDATE transactions SET pair_tag = ? WHERE id = ?", (_tag, _tx_ids[0]))
            c.execute("UPDATE capital_flows SET pair_tag = ? WHERE id = ?", (_tag, _cfs[0][0]))

    # 迁移旧版（无 [XFER:] 标签）券商导入产生的转托管入配对：
    # 民生/平安写入 BUY(remarks='转托管入'/'指定入帐'/'普通转托管入'/'转托管转入') + DEPOSIT(remarks='转托管入(<name>)')；
    # 华林写入 BUY(remarks='指定入账') + DEPOSIT(remarks='转入持仓(<name>)')。
    # 严格唯一性规则：
    # - 若同 (account_id, date, stock_name) 仅 1 笔 BUY 与 1 笔 DEPOSIT 且金额一致或旧 BUY 为 0 成本占位 → 唯一 1-对-1 迁移；
    # - 多笔同组时绝不自动配对任何 0 成本占位记录；非零金额桶仅在组内无 0 成本占位、且桶内严格 1-对-1 或全部 BUY 记录
    #   (ts_code, amount, price, fee, stamp_tax, remarks) 完全等价且数量相等时才迁移，歧义组一律留待人工核对！
    _head_tx_rows = c.execute(
        "SELECT id, account_id, date, name, ts_code, amount, price, total_amt, fee, stamp_tax, remarks "
        "FROM transactions "
        "WHERE pair_tag IS NULL AND trans_type = 'BUY' "
        "  AND remarks IN ('转托管入', '指定入帐', '指定入账', '普通转托管入', '转托管转入') "
        "ORDER BY id ASC"
    ).fetchall()
    _head_tx_by_group = _mig_defaultdict(list)
    for _r in _head_tx_rows:
        _sname = str(_r[3] or "").strip()
        if not _sname:
            continue
        _tcents = int(round(round(float(_r[7] or 0.0), 2) * 100))
        _sig = (
            str(_r[4] or ""),
            int(_r[5] or 0),
            round(float(_r[6] or 0.0), 4),
            int(round(round(float(_r[8] or 0.0), 2) * 100)),
            int(round(round(float(_r[9] or 0.0), 2) * 100)),
            str(_r[10] or ""),
        )
        _head_tx_by_group[(_r[1], _r[2], _sname)].append((_r[0], _tcents, _sig))

    for (_acc, _dt, _sname), _tx_entries in _head_tx_by_group.items():
        _expected_cf_remarks = (f"转托管入({_sname})", f"转入持仓({_sname})")
        _cf_rows = c.execute(
            "SELECT id, amount FROM capital_flows "
            "WHERE account_id = ? AND date = ? AND flow_type = 'DEPOSIT' AND pair_tag IS NULL "
            "  AND remarks IN (?, ?) "
            "ORDER BY id ASC",
            (_acc, _dt, _expected_cf_remarks[0], _expected_cf_remarks[1]),
        ).fetchall()
        if not _cf_rows:
            continue
        # 情况 1：同组严格 1-对-1
        if len(_tx_entries) == 1 and len(_cf_rows) == 1:
            _tid, _tcents, _ = _tx_entries[0]
            _cid = _cf_rows[0][0]
            _cf_cents = int(round(round(float(_cf_rows[0][1] or 0.0), 2) * 100))
            if _tcents == _cf_cents or _tcents == 0:
                _tag = f"legacy-head-{_tid}"
                c.execute("UPDATE transactions SET pair_tag = ? WHERE id = ?", (_tag, _tid))
                c.execute("UPDATE capital_flows SET pair_tag = ? WHERE id = ?", (_tag, _cid))
            continue

        # 情况 2：同组多笔记录 —— 存在 0 成本占位行时整组金额归属不可唯一判定，禁止盲配
        if any(_tcents == 0 for _, _tcents, _ in _tx_entries):
            continue
        _tx_by_cents = _mig_defaultdict(list)
        for _tid, _tcents, _sig in _tx_entries:
            _tx_by_cents[_tcents].append((_tid, _sig))
        _cf_by_cents = _mig_defaultdict(list)
        for _cf in _cf_rows:
            _cf_cents = int(round(round(float(_cf[1] or 0.0), 2) * 100))
            _cf_by_cents[_cf_cents].append(_cf[0])
        for _cents, _titems in _tx_by_cents.items():
            _cids = _cf_by_cents.get(_cents, [])
            if len(_titems) != len(_cids) or not _titems:
                continue
            # 仅当 1-对-1 或该金额桶内所有 BUY 特征完全等价时才可无歧义配对
            _unique_sigs = {_sig for _, _sig in _titems}
            if len(_titems) == 1 or len(_unique_sigs) == 1:
                for (_tid, _), _cid in zip(_titems, _cids):
                    _tag = f"legacy-head-{_tid}"
                    c.execute("UPDATE transactions SET pair_tag = ? WHERE id = ?", (_tag, _tid))
                    c.execute("UPDATE capital_flows SET pair_tag = ? WHERE id = ?", (_tag, _cid))

    # 账户内 1-对-1 pair_tag 唯一索引（仅对非空 pair_tag 生效）
    c.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_tx_account_pair_tag "
        "ON transactions(account_id, pair_tag) WHERE pair_tag IS NOT NULL"
    )
    c.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_cf_account_pair_tag "
        "ON capital_flows(account_id, pair_tag) WHERE pair_tag IS NOT NULL"
    )

    conn.commit()
    logger.info(f"✅ Database initialized at {DB_PATH}")
    migrate_legacy_reference_tables(DB_PATH, REFERENCE_DB_PATH, drop_old=True)

if __name__ == "__main__":
    init_db()
