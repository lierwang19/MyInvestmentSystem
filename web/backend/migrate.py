"""
One-time migration script: Import holdings from Excel/CSV to database.
Usage: Called by API endpoint /api/migrate/from-file
"""
import pandas as pd
import os
import sys

# Add project root to path
from web.backend.config import PROJECT_ROOT
sys.path.append(PROJECT_ROOT)

from web.backend.database import (
    ensure_fund_sub_links_schema,
    ensure_ipo_debits_schema,
    ensure_repo_trades_schema,
    get_db,
    init_db,
)
from web.backend.api.upload import UPLOAD_DIR
from web.backend.time_utils import sh_timestamp_str
from web.backend.utils import normalize_code
import logging

logger = logging.getLogger(__name__)

def migrate_holdings_from_file(account_id: str):
    """
    Read the latest uploaded holdings file for an account and import to database.
    Returns: (success: bool, message: str, imported_count: int)
    """
    # 1. Find latest file
    acc_dir = os.path.join(UPLOAD_DIR, "holdings", account_id)
    if not os.path.exists(acc_dir):
        return False, f"No holdings folder for account {account_id}", 0
    
    files = os.listdir(acc_dir)
    files.sort(reverse=True)
    if not files:
        return False, "No holdings file found", 0
    
    file_path = os.path.join(acc_dir, files[0])
    
    # 2. Read file
    try:
        if file_path.endswith(".csv"):
            df = pd.read_csv(file_path, dtype=str)
        else:
            df = pd.read_excel(file_path, dtype=str)
    except Exception as e:
        return False, f"Failed to read file: {str(e)}", 0
    
    # 3. Identify columns (heuristic)
    cols = df.columns
    
    def find_col(keywords):
        for k in keywords:
            for c in cols:
                if k in c:
                    return c
        return None
    
    code_col = find_col(["证券代码", "代码", "Code", "ts_code"])
    name_col = find_col(["证券名称", "名称", "Name"])
    cost_col = find_col(["成本价", "Cost"])
    mv_col = find_col(["参考市值", "市值", "MarketValue", "Assets"])
    qty_col = find_col(["持仓数量", "数量", "Quantity", "Share", "Shares", "当前持仓"])
    
    if not code_col:
        return False, f"Could not identify Stock Code column. Available: {cols.tolist()}", 0
    
    # 4. Connect to DB
    init_db()  # Ensure tables exist
    with get_db() as conn:
        c = conn.cursor()
        
        imported = 0
        errors = []
        
        for _, row in df.iterrows():
            try:
                ts_code = normalize_code(row[code_col])
                name = row[name_col] if name_col else ""
                cost_price = float(pd.to_numeric(row.get(cost_col, 0), errors="coerce")) if cost_col else 0
                market_value = float(pd.to_numeric(row.get(mv_col, 0), errors="coerce")) if mv_col else 0
                
                # Calculate quantity
                quantity = 0
                if qty_col:
                    quantity = float(pd.to_numeric(row.get(qty_col, 0), errors="coerce"))
                
                total_cost = cost_price * quantity if quantity > 0 else market_value  # Use MV as fallback
                
                # Insert or update
                now_ts = sh_timestamp_str()
                c.execute('''
                    INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, ts_code) 
                    DO UPDATE SET 
                        name=excluded.name,
                        quantity=excluded.quantity,
                        cost_price=excluded.cost_price,
                        total_cost=excluded.total_cost,
                        updated_at=excluded.updated_at
                ''', (account_id, ts_code, name, quantity, cost_price, total_cost, now_ts, now_ts))
                
                imported += 1
            except Exception as e:
                errors.append(f"{row.get(code_col, 'Unknown')}: {str(e)}")
        
        conn.commit()
    
    if errors:
        return True, f"Imported {imported} stocks with {len(errors)} errors: {errors[:3]}", imported
    
    return True, f"Successfully imported {imported} holdings to database", imported

if __name__ == "__main__":
    # Test
    success, msg, count = migrate_holdings_from_file("acc_789e5522")
    logger.info(f"Success: {success}, Message: {msg}, Count: {count}")

def migrate_stock_industry_columns():
    """增量迁移：为 stock_industry 表补充 name_initials 列（建表由 init_db 负责）"""
    with get_db() as conn:
        c = conn.cursor()
        try:
            c.execute("ALTER TABLE stock_industry ADD COLUMN name_initials TEXT DEFAULT ''")
            conn.commit()
        except Exception:
            pass  # 列已存在，忽略


def add_stamp_tax_column():
    """Add stamp_tax column to transactions table if it doesn't exist"""
    with get_db() as conn:
        c = conn.cursor()
        
        # Check if column exists
        c.execute("PRAGMA table_info(transactions)")
        columns = [col[1] for col in c.fetchall()]
        
        if 'stamp_tax' not in columns:
            logger.info("Adding stamp_tax column to transactions table...")
            c.execute('ALTER TABLE transactions ADD COLUMN stamp_tax REAL DEFAULT 0.0')
            conn.commit()
            logger.info("✅ stamp_tax column added successfully")
        else:
            logger.info("stamp_tax column already exists")


def migrate_brokers_transfer_fee():
    """为存量 brokers 表补充 transfer_fee_rate 列（幂等）"""
    with get_db() as conn:
        c = conn.cursor()
        c.execute("PRAGMA table_info(brokers)")
        cols = {row[1] for row in c.fetchall()}
        if "transfer_fee_rate" in cols:
            logger.info("brokers.transfer_fee_rate already exists — skipping")
            return
        c.execute("ALTER TABLE brokers ADD COLUMN transfer_fee_rate REAL DEFAULT 0.00002")
        conn.commit()
        logger.info("✅ Added brokers.transfer_fee_rate column")


def migrate_accounts_reserve_cash():
    """为存量 accounts / capital_flows 表补充场外备用金相关列（幂等）"""
    with get_db() as conn:
        c = conn.cursor()
        c.execute("PRAGMA table_info(accounts)")
        acc_cols = {row[1] for row in c.fetchall()}
        changed = False
        if "reserve_cash" not in acc_cols:
            c.execute("ALTER TABLE accounts ADD COLUMN reserve_cash REAL DEFAULT 0.0")
            changed = True
            logger.info("✅ Added accounts.reserve_cash column")
        c.execute("PRAGMA table_info(capital_flows)")
        cf_cols = {row[1] for row in c.fetchall()}
        if "reserve_cash_delta" not in cf_cols:
            c.execute("ALTER TABLE capital_flows ADD COLUMN reserve_cash_delta REAL DEFAULT 0.0")
            changed = True
            logger.info("✅ Added capital_flows.reserve_cash_delta column")
        if changed:
            conn.commit()


def migrate_strategy_columns():
    """增量迁移：种子数据 + 补充 account_id 列（建表由 init_db 负责）"""
    with get_db() as conn:
        c = conn.cursor()
        now_ts = sh_timestamp_str()

        # Seed default strategy (idempotent)
        c.execute("""
            INSERT OR IGNORE INTO strategies (id, name, description, strategy_type, selector_type, allocator_type, status, config_path, created_at, updated_at)
            VALUES ('dashu_v1', '大数投资', '基于PB/PE低估值的组合投资策略', 'value_accumulation', 'scoring', 'dashu_positioning', 'active', 'config/strategies/dashu_v1.yaml', ?, ?)
        """, (now_ts, now_ts))

        # 存量表迁移：补充 account_id 列（已存在则忽略）
        for table in ("strategy_runs", "strategy_signals", "strategy_decisions"):
            try:
                c.execute(f"ALTER TABLE {table} ADD COLUMN account_id TEXT")
            except Exception:
                pass  # column already exists

        conn.commit()
        logger.info("✅ Strategy columns migrated")


def migrate_holdings_buy_pb():
    """增量迁移：给存量 holdings 与 transactions 表加 buy_pb 列（已存在则跳过）"""
    with get_db() as conn:
        c = conn.cursor()
        changed = False
        c.execute("PRAGMA table_info(holdings)")
        h_cols = {col[1] for col in c.fetchall()}
        if h_cols and "buy_pb" not in h_cols:
            logger.info("Adding buy_pb column to holdings table...")
            c.execute("ALTER TABLE holdings ADD COLUMN buy_pb REAL DEFAULT 0.0")
            changed = True
            logger.info("✅ buy_pb column added to holdings")
        c.execute("PRAGMA table_info(transactions)")
        t_cols = {col[1] for col in c.fetchall()}
        if t_cols and "buy_pb" not in t_cols:
            logger.info("Adding buy_pb column to transactions table...")
            c.execute("ALTER TABLE transactions ADD COLUMN buy_pb REAL")
            changed = True
            logger.info("✅ buy_pb column added to transactions")
        if changed:
            conn.commit()
        else:
            logger.info("buy_pb column already exists in holdings/transactions")


def migrate_t_trading_table():
    """增量迁移：确保 t_trading_items 表及 removed_at 列存在（幂等）"""
    with get_db() as conn:
        c = conn.cursor()

        # 若表不存在则建表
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
                removed_at TEXT DEFAULT NULL,
                created_at TEXT,
                UNIQUE(account_id, transaction_id)
            )
        ''')

        # 若表已存在但缺少 removed_at 列（早期版本建表时可能没有），补列
        c.execute("PRAGMA table_info(t_trading_items)")
        columns = [col[1] for col in c.fetchall()]
        if "removed_at" not in columns:
            logger.info("Adding removed_at column to t_trading_items...")
            c.execute("ALTER TABLE t_trading_items ADD COLUMN removed_at TEXT DEFAULT NULL")
            logger.info("✅ removed_at column added to t_trading_items")

        conn.commit()


def migrate_t_trading_trade_side():
    """增量迁移：为 t_trading_items 补 trade_side 列并重建 UNIQUE 约束（幂等）"""
    with get_db() as conn:
        c = conn.cursor()

        # 检查 trade_side 列是否已存在
        c.execute("PRAGMA table_info(t_trading_items)")
        columns = [col[1] for col in c.fetchall()]

        if "trade_side" in columns:
            # 列已存在，用 PRAGMA index_list + index_info 检查唯一约束是否已包含 trade_side
            constraint_ok = False
            c.execute("PRAGMA index_list(t_trading_items)")
            for idx_row in c.fetchall():
                if idx_row[2]:  # unique == 1
                    idx_name = idx_row[1]
                    c.execute(f"PRAGMA index_info({idx_name})")
                    idx_cols = [r[2] for r in c.fetchall()]
                    if set(idx_cols) == {"account_id", "transaction_id", "trade_side"}:
                        constraint_ok = True
                        break
            if constraint_ok:
                logger.info("trade_side column and UNIQUE(account_id, transaction_id, trade_side) already present")
                return
            # 列存在但 UNIQUE 约束不包含 trade_side——仍然走重建流程
        else:
            # 先加列（为后续重建准备数据）
            c.execute("ALTER TABLE t_trading_items ADD COLUMN trade_side TEXT NOT NULL DEFAULT 'BUY'")
            logger.info("Added trade_side column to t_trading_items")

        # 重建表以更新 UNIQUE 约束：(account_id, transaction_id) → (account_id, transaction_id, trade_side)
        # 先清理上次异常中断可能残留的脏中间表，否则 IF NOT EXISTS 会跳过建表、
        # INSERT OR IGNORE 静默丢行，最终 RENAME 出结构错误的表。
        c.execute("DROP TABLE IF EXISTS t_trading_items_new")
        c.execute('''
            CREATE TABLE IF NOT EXISTS t_trading_items_new (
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
        c.execute('''
            INSERT OR IGNORE INTO t_trading_items_new
                (id, account_id, transaction_id, ts_code, name,
                 buy_price, buy_quantity, buy_date, trade_side, removed_at, created_at)
            SELECT id, account_id, transaction_id, ts_code, name,
                   buy_price, buy_quantity, buy_date, trade_side, removed_at, created_at
            FROM t_trading_items
        ''')
        c.execute("DROP TABLE t_trading_items")
        c.execute("ALTER TABLE t_trading_items_new RENAME TO t_trading_items")

        conn.commit()
        logger.info("✅ t_trading_items rebuilt with trade_side column and updated UNIQUE constraint")


def migrate_watchlist_table():
    """增量迁移：确保 watchlist_stocks 表存在（对已初始化的老库补表，幂等）"""
    with get_db() as conn:
        c = conn.cursor()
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
        columns = {row[1] for row in conn.execute('PRAGMA table_info(watchlist_stocks)')}
        for column in ('added_price_time', 'added_price_source', 'added_at'):
            if column not in columns:
                conn.execute(f'ALTER TABLE watchlist_stocks ADD COLUMN {column} TEXT')
        conn.commit()
        logger.info("✅ watchlist_stocks table ensured")


def migrate_hk_stocks_table():
    """增量迁移：hk_stocks 已迁至 reference_data.db，由 init_reference_db() 统一维护"""
    from web.backend.database import init_reference_db
    init_reference_db()


def migrate_ipo_calendar_table():
    """增量迁移：ipo_calendar 已迁至 reference_data.db，由 init_reference_db() 统一维护"""
    from web.backend.database import init_reference_db
    init_reference_db()
def migrate_archived_holdings_unique():
    """增量迁移：为存量库的 archived_holdings 表补充 UNIQUE(account_id, ts_code) 约束。

    SQLite 不支持直接 ALTER TABLE ADD CONSTRAINT，需重建表。
    迁移前会对重复行去重（保留 id 最大的那条，即最新记录）。
    已有约束的库重入此函数是幂等的（先检测索引是否存在）。

    安全性：重建前先 DROP TABLE IF EXISTS archived_holdings_new，
    确保上次迁移异常中断留下的半成品中间表不会干扰本次迁移。
    整个重建流程在同一事务内完成，保证原子性。
    """
    with get_db() as conn:
        c = conn.cursor()

        from web.backend.database import backfill_stock_cost_baselines

        # 若 archived_holdings 表尚不存在，仍确保独立账本基线表存在后返回
        if not c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='archived_holdings'"
        ).fetchone():
            backfill_stock_cost_baselines(c)
            conn.commit()
            return

        # 检查是否已有 UNIQUE(account_id, ts_code) 约束
        c.execute("PRAGMA index_list(archived_holdings)")
        for idx_row in c.fetchall():
            if idx_row[2]:  # unique == 1
                idx_name = idx_row[1]
                c.execute(f"PRAGMA index_info({idx_name})")
                idx_cols = {r[2] for r in c.fetchall()}
                if idx_cols == {"account_id", "ts_code"}:
                    # 已有唯一约束时仍需确保基线/来源列及 stock_cost_baselines 建表与幂等回填同步
                    cur_cols = {r[1] for r in c.execute("PRAGMA table_info(archived_holdings)").fetchall()}
                    for col_name, col_ddl in (
                        ("baseline_cost", "REAL DEFAULT 0.0"),
                        ("baseline_qty", "INTEGER DEFAULT 0"),
                        ("is_manual", "INTEGER DEFAULT -1"),
                    ):
                        if col_name not in cur_cols:
                            c.execute(f"ALTER TABLE archived_holdings ADD COLUMN {col_name} {col_ddl}")
                    backfill_stock_cost_baselines(c)
                    conn.commit()
                    logger.info("archived_holdings already has UNIQUE(account_id, ts_code) — baselines synced")
                    return

        logger.info("Rebuilding archived_holdings to add UNIQUE(account_id, ts_code)...")

        # 0. 清理上次可能中断留下的半成品中间表，防止 IF NOT EXISTS 静默复用旧表
        c.execute("DROP TABLE IF EXISTS archived_holdings_new")

        # 1. 建干净的新表（含唯一约束与 baseline_cost / baseline_qty / is_manual）
        c.execute('''
            CREATE TABLE archived_holdings_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL,
                ts_code TEXT NOT NULL,
                stock_name TEXT,
                total_buy_amount REAL DEFAULT 0,
                total_sell_amount REAL DEFAULT 0,
                total_dividend REAL DEFAULT 0,
                total_profit REAL DEFAULT 0,
                profit_pct REAL DEFAULT 0,
                total_fees REAL DEFAULT 0,
                first_buy_date TEXT,
                last_sell_date TEXT,
                last_closed_date TEXT,
                last_closed_tx_id INTEGER,
                baseline_cost REAL DEFAULT 0.0,
                baseline_qty INTEGER DEFAULT 0,
                is_manual INTEGER DEFAULT 0,
                archived_at TEXT,
                FOREIGN KEY (account_id) REFERENCES accounts(id),
                UNIQUE(account_id, ts_code)
            )
        ''')

        # 2. 迁移数据：对重复 (account_id, ts_code) 仅保留 id 最大的那条（最新记录），保留 baseline_cost/baseline_qty/is_manual；
        #    若同标的被合并的重复行中存在任意来源未知（is_manual < 0）且缺清仓日的旧归档，在保留行上保守维持未知清仓边界（last_sell_date = NULL）
        old_cols = {r[1] for r in c.execute("PRAGMA table_info(archived_holdings)").fetchall()}
        bc_expr = "COALESCE(baseline_cost, 0.0)" if "baseline_cost" in old_cols else "0.0"
        bq_expr = "COALESCE(baseline_qty, 0)" if "baseline_qty" in old_cols else "0"
        man_expr = "COALESCE(is_manual, -1)" if "is_manual" in old_cols else "-1"
        lcd_expr = "last_closed_date" if "last_closed_date" in old_cols else "NULL"
        lct_expr = "last_closed_tx_id" if "last_closed_tx_id" in old_cols else "NULL"
        unk_man_cond = "COALESCE(dup.is_manual, -1) < 0" if "is_manual" in old_cols else "1"
        lsd_expr = (
            f"CASE WHEN {man_expr} < 0 AND EXISTS ("
            f"  SELECT 1 FROM archived_holdings dup "
            f"  WHERE dup.account_id = archived_holdings.account_id "
            f"    AND dup.ts_code = archived_holdings.ts_code "
            f"    AND {unk_man_cond} "
            f"    AND TRIM(COALESCE(dup.last_sell_date, '')) = ''"
            f") THEN NULL "
            f"WHEN {man_expr} < 0 THEN ("
            f"  SELECT MAX(dup.last_sell_date) FROM archived_holdings dup "
            f"  WHERE dup.account_id = archived_holdings.account_id "
            f"    AND dup.ts_code = archived_holdings.ts_code "
            f"    AND {unk_man_cond}"
            f") ELSE last_sell_date END"
        )
        c.execute(f'''
            INSERT INTO archived_holdings_new
                (id, account_id, ts_code, stock_name,
                 total_buy_amount, total_sell_amount, total_dividend,
                 total_profit, profit_pct, total_fees,
                 first_buy_date, last_sell_date, last_closed_date, last_closed_tx_id,
                 baseline_cost, baseline_qty, is_manual, archived_at)
            SELECT id, account_id, ts_code, stock_name,
                   total_buy_amount, total_sell_amount, total_dividend,
                   total_profit, profit_pct, total_fees,
                   first_buy_date, {lsd_expr}, {lcd_expr}, {lct_expr},
                   {bc_expr}, {bq_expr}, {man_expr}, archived_at
            FROM archived_holdings
            WHERE id IN (
                SELECT MAX(id)
                FROM archived_holdings
                GROUP BY account_id, ts_code
            )
        ''')

        # 3. 原子替换：DROP + RENAME 在同一事务内，并共用统一回填逻辑
        c.execute("DROP TABLE archived_holdings")
        c.execute("ALTER TABLE archived_holdings_new RENAME TO archived_holdings")
        backfill_stock_cost_baselines(c)

        conn.commit()
        logger.info("✅ archived_holdings rebuilt with UNIQUE(account_id, ts_code)")


def migrate_stock_pool_score_columns():
    """增量迁移：为存量 stock_pool 表补充打分明细及版本签名列（幂等）

    新库由 init_db 直接带全列；这里只给旧库补列，重复执行安全。
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute("PRAGMA table_info(stock_pool)")
        cols = {row[1] for row in c.fetchall()}
        if not cols:
            logger.info("stock_pool 表尚不存在 — 跳过（init_db 将以完整 schema 创建）")
            return
        added = []
        for col, col_type in (
            ("anchor_pe", "REAL"),
            ("pb_score", "REAL"),
            ("pe_score", "REAL"),
            ("dist_score", "REAL"),
            ("low_252d", "REAL"),
            ("valuation_date", "TEXT"),
            ("valuation_signature", "TEXT"),
            ("scoring_config_hash", "TEXT"),
        ):
            if col in cols:
                continue
            c.execute(f"ALTER TABLE stock_pool ADD COLUMN {col} {col_type}")
            added.append(col)
        if not added:
            logger.info("stock_pool score columns already exist — skipping")
            return
        conn.commit()
        logger.info("✅ Added stock_pool.%s column(s)", ", ".join(added))


def migrate_compute_cache_tables():
    """增量迁移：确保 user_data.db 的 asset_history_cache 与 reference_data.db 公共基础表存在（幂等）"""
    with get_db() as conn:
        c = conn.cursor()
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
        conn.commit()
        logger.info("✅ User compute cache table ensured (asset_history_cache)")

    from web.backend.database import init_reference_db, get_reference_db
    init_reference_db()
    with get_reference_db() as rconn:
        rc = rconn.cursor()
        existing_iv_cols = {
            r[1] for r in rc.execute("PRAGMA table_info(industry_valuation_summary)").fetchall()
        }
        for col, col_ddl in (
            ("pb_p0", "REAL"),
            ("pe_p0", "REAL"),
            ("pb_p10", "REAL"),
            ("pe_p10", "REAL"),
            ("source_stamp", "TEXT DEFAULT ''"),
        ):
            if col not in existing_iv_cols:
                rc.execute(f"ALTER TABLE industry_valuation_summary ADD COLUMN {col} {col_ddl}")
        rconn.commit()
        logger.info("✅ Reference database tables ensured (fx_rates, industry_valuation, reference_price_cache)")


def migrate_strategy_tools_columns():
    """增量迁移：为策略运行、决策状态及回测扩展字段补充新列与查询索引（幂等）。"""
    migrations = {
        "strategy_runs": [
            ("meta_json", "TEXT"),
        ],
        "strategy_decisions": [
            ("status", "TEXT DEFAULT 'pending'"),
            ("updated_at", "TEXT"),
        ],
        "backtests": [
            ("params_json", "TEXT"),
            ("progress", "INTEGER DEFAULT 0"),
            ("progress_msg", "TEXT"),
        ],
        "backtest_nav": [
            ("benchmark_nav", "REAL"),
            ("market_pb", "REAL"),
            ("drawdown_pct", "REAL"),
        ],
        "backtest_trades": [
            ("industry", "TEXT"),
        ],
        "holdings": [
            ("snapshot_as_of", "TEXT"),
        ],
        "archived_holdings": [
            ("last_closed_date", "TEXT"),
            ("last_closed_tx_id", "INTEGER"),
        ],
        "stock_cost_baselines": [
            ("snapshot_as_of", "TEXT"),
        ],
        "risk_flags": [
            ("major_event_text", "TEXT DEFAULT ''"),
        ],
    }

    with get_db() as conn:
        c = conn.cursor()
        added = []
        for table, cols_to_add in migrations.items():
            c.execute(f"PRAGMA table_info({table})")
            existing = {row[1] for row in c.fetchall()}
            if not existing:
                continue
            for col_name, col_def in cols_to_add:
                if col_name not in existing:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")
                    added.append(f"{table}.{col_name}")

        c.execute("CREATE INDEX IF NOT EXISTS idx_strategy_runs_lookup ON strategy_runs(strategy_id, account_id, created_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_strategy_signals_run ON strategy_signals(run_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_strategy_decisions_run ON strategy_decisions(run_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_backtest_nav_lookup ON backtest_nav(backtest_id, date)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_backtest_trades_lookup ON backtest_trades(backtest_id, date)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_backtest_positions_lookup ON backtest_positions(backtest_id, date)")
        tx_cols_mig = {row[1] for row in c.execute("PRAGMA table_info(transactions)").fetchall()}
        if "orig_sig" in tx_cols_mig:
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_transactions_account_orig_sig "
                "ON transactions(account_id, orig_sig)"
            )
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
        ss_prog_cols = {row[1] for row in c.execute("PRAGMA table_info(screenshot_import_progress)").fetchall()}
        if "item_sig" not in ss_prog_cols:
            c.execute("ALTER TABLE screenshot_import_progress ADD COLUMN item_sig TEXT DEFAULT ''")
        if "preview_sig" not in ss_prog_cols:
            c.execute("ALTER TABLE screenshot_import_progress ADD COLUMN preview_sig TEXT DEFAULT ''")
        conn.commit()

        if added:
            logger.info("✅ Added strategy tools columns: %s", ", ".join(added))
        else:
            logger.info("Strategy tools columns already exist — skipping")


def migrate_transactions_fee_source():
    """增量迁移：为 transactions 表补充两级税费字段（fee_source, est_fee, est_stamp_tax），存量默认 'confirmed'（幂等）。"""
    with get_db() as conn:
        c = conn.cursor()
        c.execute("PRAGMA table_info(transactions)")
        existing = {row[1] for row in c.fetchall()}
        if not existing:
            return
        added = []
        for col_name, col_def in (
            ("fee_source", "TEXT DEFAULT 'confirmed'"),
            ("est_fee", "REAL"),
            ("est_stamp_tax", "REAL"),
        ):
            if col_name not in existing:
                c.execute(f"ALTER TABLE transactions ADD COLUMN {col_name} {col_def}")
                added.append(col_name)
        if added:
            conn.commit()
            logger.info("✅ Added transactions fee_source columns: %s", ", ".join(added))
        else:
            logger.info("transactions fee_source columns already exist — skipping")


def migrate_screenshot_keywords_capital_flows():
    """增量迁移：若 system_settings.screenshot_keywords 尚未拆分 DEPOSIT/WITHDRAW，将银证转账关键词从 IGNORE 迁移出来（幂等）。"""
    import json as _json

    with get_db() as conn:
        c = conn.cursor()
        row = c.execute(
            "SELECT value FROM system_settings WHERE key = 'screenshot_keywords'"
        ).fetchone()
        if not row or not row[0]:
            return
        try:
            kw_map = _json.loads(row[0])
        except Exception:
            return
        if not isinstance(kw_map, dict):
            return
        if "DEPOSIT" in kw_map or "WITHDRAW" in kw_map:
            return

        ignore_list = list(kw_map.get("IGNORE") or [])
        deposit_kws = ["银行转证券"]
        withdraw_kws = ["证券转银行"]
        for kw in ignore_list:
            if kw == "银行转证券" and kw not in deposit_kws:
                deposit_kws.append(kw)
            elif kw == "证券转银行" and kw not in withdraw_kws:
                withdraw_kws.append(kw)
        new_ignore = [kw for kw in ignore_list if kw not in ("银行转证券", "证券转银行")]

        updated = {}
        for k, v in kw_map.items():
            if k == "IGNORE":
                continue
            updated[k] = v
        updated["DEPOSIT"] = deposit_kws
        updated["WITHDRAW"] = withdraw_kws
        updated["IGNORE"] = new_ignore

        c.execute(
            "UPDATE system_settings SET value = ?, updated_at = ? WHERE key = 'screenshot_keywords'",
            (_json.dumps(updated, ensure_ascii=False), sh_timestamp_str()),
        )
        conn.commit()
        logger.info("✅ Migrated screenshot_keywords to include DEPOSIT/WITHDRAW")


def migrate_capital_flow_idempotency():
    """增量迁移：确保 capital_flow_idempotency 幂等表存在（幂等）。"""
    with get_db() as conn:
        c = conn.cursor()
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
        conn.commit()


def migrate_repo_trades_table():
    """增量迁移：确保 repo_trades 逆回购配对收益表及索引存在且兼容跨月同号（单事务原子迁移，幂等）。"""
    with get_db() as conn:
        ensure_repo_trades_schema(conn.cursor())


def migrate_ipo_debits_table():
    """增量迁移：确保 ipo_debits 认购扣款表及索引存在（幂等）。"""
    with get_db() as conn:
        orig_iso = conn.isolation_level
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            ensure_ipo_debits_schema(conn.cursor())
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.isolation_level = orig_iso


def migrate_fund_sub_links_table():
    """增量迁移：确保 fund_sub_links 基金申购-转入去重关联表及索引存在（幂等）。"""
    with get_db() as conn:
        orig_iso = conn.isolation_level
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            ensure_fund_sub_links_schema(conn.cursor())
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.isolation_level = orig_iso


def migrate_capital_flows_hk_portfolio_fee():
    """增量迁移：将历史按 WITHDRAW 入库的港股通组合费归类为独立 flow_type='FEE'（幂等，不影响账户现金余额）。"""
    with get_db() as conn:
        orig_iso = conn.isolation_level
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            c = conn.cursor()
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='capital_flows'").fetchone():
                c.execute(
                    "UPDATE capital_flows SET flow_type = 'FEE' "
                    "WHERE flow_type = 'WITHDRAW' AND TRIM(COALESCE(remarks, '')) = '港股通组合费'"
                )
                if c.rowcount:
                    logger.info(f"✅ Migrated {c.rowcount} 港股通组合费 rows from WITHDRAW to FEE")
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.isolation_level = orig_iso
