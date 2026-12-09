#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
无损将 7 张公共基础数据/派生缓存表从 user_data.db 拆分迁移至 reference_data.db，
在源库写锁保护下迁移并校验行数，随后对 user_data.db 执行 VACUUM 瘦身。
"""
import os
import sqlite3
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from web.backend.config import USER_DB_PATH, REFERENCE_DB_PATH
from web.backend.database import migrate_legacy_reference_tables


def migrate(user_db: str = USER_DB_PATH, ref_db: str = REFERENCE_DB_PATH, drop_and_vacuum: bool = True):
    migrated = migrate_legacy_reference_tables(
        user_db_path=user_db,
        ref_db_path=ref_db,
        drop_old=drop_and_vacuum,
    )
    if drop_and_vacuum and migrated and os.path.isfile(user_db):
        ucon = sqlite3.connect(user_db, timeout=30)
        try:
            ucon.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            ucon.execute("VACUUM")
            ucon.commit()
        finally:
            ucon.close()
    return migrated


if __name__ == "__main__":
    before_mb = round(os.path.getsize(USER_DB_PATH) / 1024 / 1024, 2)
    res = migrate()
    after_mb = round(os.path.getsize(USER_DB_PATH) / 1024 / 1024, 2)
    ref_mb = round(os.path.getsize(REFERENCE_DB_PATH) / 1024 / 1024, 2)
    print(f"user_data.db: {before_mb} MB -> {after_mb} MB")
    print(f"reference_data.db: {ref_mb} MB")
    for k, v in res.items():
        print(f"  {k}: {v}")
