#!/usr/bin/env python3
"""Safe offline/scheduled backup tool for user_data.db and whitelisted configs.

Uses SQLite Online Backup API (read-only source URI) + integrity/schema
validation (`validate_user_db`), fsyncs archive & directory before rotation,
serializes concurrent runs with flock, and defends against config symlinks.

Typical cron / systemd timer usage:
    .test-env/venv/bin/python scripts/tools/backup_user_db.py \
        --out-dir data/deployment_backups/scheduled --keep 30

Optional off-site sync (e.g. Cloudflare R2 / S3 / NAS via rclone):
    rclone copy data/deployment_backups/scheduled r2:my-bucket/invest-backups
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import stat
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

_CODE_ROOT = Path(__file__).resolve().parents[2]
_ENV_ROOT = os.environ.get("MIS_PROJECT_ROOT", "").strip()
PROJECT_ROOT = Path(_ENV_ROOT).expanduser().resolve() if _ENV_ROOT else _CODE_ROOT
if str(_CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CODE_ROOT))

try:
    import fcntl
except ImportError:
    from web.backend import file_lock as fcntl

from web.backend.api.system import RESTORABLE_CONFIG_FILES
from web.backend.config import USER_DB_PATH
from web.backend.database import validate_user_db
from web.backend.time_utils import sh_compact_timestamp


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _fsync_file(path: Path) -> None:
    if sys.platform == "win32":
        try:
            fd = os.open(str(path), os.O_RDWR | getattr(os, "O_BINARY", 0))
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)
        return
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    if sys.platform == "win32":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(str(path), flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_whitelisted_config_bytes(project_root: Path, rel_cfg: str) -> bytes | None:
    """Safely read a whitelisted config file without following any symlinks along the path."""
    parts = Path(rel_cfg).parts
    if not parts or parts[0] != "config" or any(p in {"", ".", ".."} for p in parts):
        return None

    if sys.platform == "win32":
        root_res = project_root.resolve()
        if project_root.is_symlink():
            return None
        probe = root_res
        for comp in parts:
            probe = probe / comp
            try:
                st = probe.lstat()
            except OSError:
                return None
            if stat.S_ISLNK(st.st_mode):
                return None
        resolved = probe.resolve()
        if not resolved.is_relative_to(root_res) or not resolved.is_file():
            return None
        try:
            return resolved.read_bytes()
        except OSError:
            return None

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)

    root_fd = os.open(str(project_root.resolve()), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    opened_fds: list[int] = [root_fd]
    try:
        cur_fd = root_fd
        for comp in parts[:-1]:
            try:
                nxt = os.open(comp, dir_flags, dir_fd=cur_fd)
            except OSError:
                return None
            opened_fds.append(nxt)
            cur_fd = nxt

        try:
            ffd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
        except OSError:
            return None

        with os.fdopen(ffd, "rb") as fp:
            st = os.fstat(fp.fileno())
            if not stat.S_ISREG(st.st_mode):
                return None
            return fp.read()
    finally:
        for fd in reversed(opened_fds):
            try:
                os.close(fd)
            except OSError:
                pass


def verify_backup_archive(archive_path: Path) -> dict:
    """Verify full ZIP CRC integrity, duplicate-free members, manifest consistency, and SQLite schema."""
    if not archive_path.is_file():
        raise FileNotFoundError(f"Backup archive not found: {archive_path}")

    with zipfile.ZipFile(archive_path, mode="r") as zf:
        raw_names = zf.namelist()
        if len(raw_names) != len(set(raw_names)):
            raise ValueError("Backup archive contains duplicate member names")

        bad_member = zf.testzip()
        if bad_member is not None:
            raise ValueError(f"Backup archive CRC check failed for member: {bad_member}")

        names = set(raw_names)
        if "data/user_data.db" not in names:
            raise ValueError("Backup archive missing data/user_data.db")
        if "backup_manifest.json" not in names:
            raise ValueError("Backup archive missing backup_manifest.json")

        try:
            manifest = json.loads(zf.read("backup_manifest.json").decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"Invalid backup_manifest.json: {exc}") from exc

        if not isinstance(manifest, dict) or not isinstance(manifest.get("included_configs"), list):
            raise ValueError("Malformed backup_manifest.json structure")

        expected_configs = set(manifest["included_configs"])
        actual_configs = names - {"data/user_data.db", "backup_manifest.json"}
        if expected_configs != actual_configs:
            raise ValueError(
                f"Manifest config list mismatch: expected {sorted(expected_configs)}, got {sorted(actual_configs)}"
            )

        tmp_db: str | None = None
        try:
            fd, tmp_db = tempfile.mkstemp(suffix=".db")
            os.close(fd)
            with zf.open("data/user_data.db", "r") as src, open(tmp_db, "wb") as dst:
                for chunk in iter(lambda: src.read(1024 * 1024), b""):
                    dst.write(chunk)
            validate_user_db(tmp_db)
            db_size = os.path.getsize(tmp_db)
        finally:
            if tmp_db and os.path.exists(tmp_db):
                os.unlink(tmp_db)

    return {
        "archive": str(archive_path),
        "verified": True,
        "integrity_verified": True,
        "db_bytes": db_size,
        "members": sorted(names),
        "sha256": _sha256_file(archive_path),
    }


def create_user_backup(
    *,
    db_path: Path,
    out_dir: Path,
    project_root: Path = PROJECT_ROOT,
    keep: int = 30,
    prefix: str = "user_backup_",
) -> dict:
    """Create, fsync, and verify an atomic backup zip of user_data.db + whitelisted config files."""
    if not db_path.exists() or db_path.is_symlink() or db_path.parent.is_symlink() or not db_path.is_file():
        raise FileNotFoundError(f"Invalid user_data.db path: {db_path}")

    out_dir.mkdir(parents=True, exist_ok=True)
    lock_path = out_dir / ".backup_user_db.lock"

    with lock_path.open("a+", encoding="utf-8") as lock_fp:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
        try:
            ts = sh_compact_timestamp()
            existing_same_ts = [p.name for p in out_dir.glob(f"{prefix}{ts}*.zip") if p.is_file()]
            if not existing_same_ts:
                final_zip = out_dir / f"{prefix}{ts}.zip"
            else:
                max_seq = 0
                base_prefix = f"{prefix}{ts}_"
                for name in existing_same_ts:
                    if name.startswith(base_prefix) and name.endswith(".zip"):
                        suffix = name[len(base_prefix) : -4]
                        if suffix.isdigit():
                            max_seq = max(max_seq, int(suffix))
                seq = max_seq + 1
                final_zip = out_dir / f"{prefix}{ts}_{seq:02d}.zip"
                while final_zip.exists():
                    seq += 1
                    final_zip = out_dir / f"{prefix}{ts}_{seq:02d}.zip"

            tmp_db: str | None = None
            tmp_zip: str | None = None
            try:
                fd_db, tmp_db = tempfile.mkstemp(suffix=".db", dir=str(out_dir))
                os.close(fd_db)
                fd_zip, tmp_zip = tempfile.mkstemp(suffix=".zip.tmp", dir=str(out_dir))
                os.close(fd_zip)

                # 1. Online SQLite Backup API from strict read-only URI.
                src = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
                try:
                    src.execute("PRAGMA busy_timeout=15000")
                    dst = sqlite3.connect(tmp_db, timeout=15)
                    try:
                        src.backup(dst)
                    finally:
                        dst.close()
                finally:
                    src.close()

                # 2. Verify snapshot before packaging.
                validate_user_db(tmp_db)

                # 3. Package snapshot + whitelisted restorable configs (no symlinks) + manifest.
                included_configs: list[str] = []
                with zipfile.ZipFile(tmp_zip, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.write(tmp_db, "data/user_data.db")
                    for rel_cfg in sorted(RESTORABLE_CONFIG_FILES):
                        data = _read_whitelisted_config_bytes(project_root, rel_cfg)
                        if data is not None:
                            zf.writestr(rel_cfg, data)
                            included_configs.append(rel_cfg)

                    manifest = {
                        "created_at_utc": datetime.now(timezone.utc).isoformat(),
                        "source_db": str(db_path),
                        "included_configs": included_configs,
                    }
                    zf.writestr("backup_manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))

                # 4. Durability barrier: fsync archive file before atomic rename, then fsync directory.
                _fsync_file(Path(tmp_zip))
                os.replace(tmp_zip, final_zip)
                tmp_zip = None
                _fsync_dir(out_dir)
            finally:
                if tmp_db and os.path.exists(tmp_db):
                    os.unlink(tmp_db)
                if tmp_zip and os.path.exists(tmp_zip):
                    os.unlink(tmp_zip)

            # 5. Verify the final durable archive end-to-end before rotating old archives.
            result = verify_backup_archive(final_zip)

            # 6. Rotate old backups only after the new archive is fsynced and verified.
            # Never delete the newly created archive (`final_zip`).
            removed: list[str] = []
            if keep > 0:
                other_archives = sorted(
                    (
                        p
                        for p in out_dir.glob(f"{prefix}*.zip")
                        if p.is_file() and p.resolve() != final_zip.resolve()
                    ),
                    key=lambda p: (p.stat().st_mtime_ns, p.name),
                    reverse=True,
                )
                for stale in other_archives[max(0, keep - 1) :]:
                    stale.unlink(missing_ok=True)
                    removed.append(str(stale))
                if removed:
                    _fsync_dir(out_dir)

            result["removed"] = removed
            return result
        finally:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create or verify a safe user_data.db backup archive.")
    parser.add_argument(
        "--db",
        type=Path,
        default=Path(USER_DB_PATH),
        help="Path to user_data.db (default: config.USER_DB_PATH)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=PROJECT_ROOT / "data" / "deployment_backups" / "scheduled",
        help="Output directory for backup archives",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=30,
        help="Number of recent archives to retain (0 disables rotation)",
    )
    parser.add_argument(
        "--verify-only",
        type=Path,
        default=None,
        help="Verify an existing backup zip instead of creating a new one",
    )
    args = parser.parse_args(argv)

    if args.verify_only is not None:
        info = verify_backup_archive(args.verify_only)
    else:
        info = create_user_backup(
            db_path=args.db,
            out_dir=args.out_dir,
            project_root=PROJECT_ROOT,
            keep=max(0, args.keep),
        )

    print(json.dumps(info, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
