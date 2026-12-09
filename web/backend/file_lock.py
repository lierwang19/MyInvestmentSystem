# -*- coding: utf-8 -*-
"""Cross-platform advisory file locking (fcntl on Unix/macOS, msvcrt on Windows)."""
from __future__ import annotations

import os
import sys
import time

if sys.platform != "win32":
    import fcntl as _fcntl

    LOCK_SH = _fcntl.LOCK_SH
    LOCK_EX = _fcntl.LOCK_EX
    LOCK_NB = _fcntl.LOCK_NB
    LOCK_UN = _fcntl.LOCK_UN

    def flock(fd_or_file, operation: int) -> None:
        _fcntl.flock(fd_or_file, operation)
else:
    import errno
    import msvcrt

    LOCK_SH = 1
    LOCK_EX = 2
    LOCK_NB = 4
    LOCK_UN = 8

    _RETRYABLE_ERRNOS = {errno.EACCES, errno.EDEADLK}

    def _to_fd(fd_or_file) -> int:
        return fd_or_file if isinstance(fd_or_file, int) else fd_or_file.fileno()

    def _is_lock_contention(exc: OSError) -> bool:
        return (
            isinstance(exc, PermissionError)
            or exc.errno in _RETRYABLE_ERRNOS
            or getattr(exc, "winerror", None) in (32, 33, 36)
        )

    def flock(fd_or_file, operation: int) -> None:
        fd = _to_fd(fd_or_file)
        non_blocking = bool(operation & LOCK_NB)
        op = operation & ~LOCK_NB

        # Ensure file has at least 1 byte so byte-0 locking works on empty lock files.
        cur_pos = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            os.lseek(fd, 0, os.SEEK_END)
            if os.lseek(fd, 0, os.SEEK_CUR) == 0:
                try:
                    os.write(fd, b"\x00")
                except OSError as exc:
                    # Another process may have just written and locked byte 0 (WinError 33).
                    if not _is_lock_contention(exc):
                        raise
            os.lseek(fd, 0, os.SEEK_SET)

            if op == LOCK_UN:
                try:
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
                return

            if non_blocking:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    if _is_lock_contention(exc):
                        raise BlockingIOError(str(exc)) from exc
                    raise
                return

            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    return
                except OSError as exc:
                    if not _is_lock_contention(exc):
                        raise
                    time.sleep(0.05)
        finally:
            try:
                os.lseek(fd, cur_pos, os.SEEK_SET)
            except OSError:
                pass
