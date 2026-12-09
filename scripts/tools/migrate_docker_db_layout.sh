#!/usr/bin/env bash
(
set -eu
docker-compose down
# 同时关闭本地后端及所有 ETL/其他 SQLite 连接；迁移期间不可写库。
mkdir -p data
# 先检查两个库及全部目标，避免覆盖已有库或迁移到一半才发现冲突。
for db in market.db user_data.db; do
    test -f "$db" || { echo "缺少旧库：$db，停止迁移" >&2; exit 1; }
    for suffix in '' -wal -shm; do
        test ! -e "data/$db$suffix" || { echo "目标已存在：data/$db$suffix，停止迁移" >&2; exit 1; }
    done
done
for db in market.db user_data.db; do
    for suffix in '' -wal -shm; do
        if test -f "$db$suffix"; then
            mv "$db$suffix" "data/$db$suffix"
        fi
    done
done
# 确认读取的主库及 WAL 完整，错误时不启动。
python3 - <<'PY'
import sqlite3
from pathlib import Path
for name in ('market.db', 'user_data.db'):
    with sqlite3.connect((Path('data') / name).resolve().as_uri() + '?mode=ro', uri=True) as conn:
        if conn.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise SystemExit(f'{name} 完整性检查失败，停止启动')
PY
docker-compose up -d --build
docker-compose logs backend | grep -E '(user_data|market)\.db ->'
)
