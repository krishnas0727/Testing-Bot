"""Transactional Multi-User Database Migration Engine for SQLite.

Provides safe, versioned, idempotent database schema migrations for the DEX Arbitrage Bot.
Enforces:
- WAL checkpointing before backup
- Atomic online SQLite backup with PRAGMA integrity_check
- Exact row count preservation across all 7 tables
- Schema migration tracking via `schema_migrations`
- Dynamic legacy owner resolution (never hardcoded, no collisions)
- Strict table rebuilds ensuring `user_id INTEGER NOT NULL REFERENCES users(id)` with NO DEFAULT clause on all seven tables
- Proper SQLite PRAGMA foreign_keys timing (toggled outside transactions)
- Controlled rollback hierarchy (Level 1 transactional rollback first, Level 2 recovery only if corrupted)
"""

import os
import sys
import time
import sqlite3
import shutil
from typing import Dict, Any, Tuple, List, Optional

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import config


def get_active_db_path() -> str:
    """Return active SQLite database path from config."""
    return getattr(config, "DATABASE_NAME", os.path.join(BASE_DIR, "data", "trades.db"))


def get_backups_dir() -> str:
    """Return active backups directory path from config."""
    data_dir = getattr(config, "DATA_DIR", os.path.join(BASE_DIR, "data"))
    return os.path.join(data_dir, "backups")


def count_all_table_rows(conn: sqlite3.Connection) -> Dict[str, int]:
    """Query row counts for all application data tables (excluding metadata/sqlite tables)."""
    cursor = conn.cursor()
    cursor.execute("""
        SELECT name FROM sqlite_master
        WHERE type='table'
          AND name NOT LIKE 'sqlite_%'
          AND name != 'schema_migrations'
    """)
    tables = [r[0] for r in cursor.fetchall()]
    counts = {}
    for tbl in tables:
        try:
            cursor.execute(f'SELECT COUNT(*) FROM "{tbl}"')
            counts[tbl] = cursor.fetchone()[0]
        except Exception:
            counts[tbl] = 0
    return counts


def create_timestamped_backup(db_path: Optional[str] = None) -> Tuple[str, Dict[str, int]]:
    """Create a verified, timestamped online backup of the SQLite database.

    1. Checkpoints WAL journal to the main database file.
    2. Uses SQLite Online Backup API for an atomic snapshot.
    3. Verifies backup file with PRAGMA integrity_check.
    4. Compares table row counts between source and backup.
    5. Returns (backup_path, row_counts).
    """
    if db_path is None:
        db_path = get_active_db_path()

    if not os.path.exists(db_path):
        raise FileNotFoundError(f"Database file not found at: {db_path}")

    backups_dir = get_backups_dir()
    os.makedirs(backups_dir, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    backup_filename = f"trades_backup_{ts}.db"
    backup_path = os.path.join(backups_dir, backup_filename)

    # 1. Connect to source database and checkpoint WAL
    source_conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        source_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception as e:
        print(f"[Migration Backup] Notice: wal_checkpoint warning: {e}", flush=True)

    source_counts = count_all_table_rows(source_conn)

    # 2. Perform atomic online backup using SQLite backup API
    backup_conn = sqlite3.connect(backup_path, timeout=30.0)
    try:
        source_conn.backup(backup_conn)
    finally:
        backup_conn.close()
        source_conn.close()

    # 3. Verify backup file integrity
    verify_conn = sqlite3.connect(backup_path, timeout=30.0)
    try:
        cur = verify_conn.cursor()
        cur.execute("PRAGMA integrity_check")
        check_res = cur.fetchone()[0]
        if str(check_res).lower() != "ok":
            raise RuntimeError(f"Backup integrity check failed: {check_res}")

        backup_counts = count_all_table_rows(verify_conn)
    finally:
        verify_conn.close()

    # 4. Verify row count parity
    for tbl, count in source_counts.items():
        if tbl not in backup_counts or backup_counts[tbl] != count:
            raise RuntimeError(
                f"Backup row count mismatch for table '{tbl}': "
                f"source={count}, backup={backup_counts.get(tbl)}"
            )

    print(f"[Migration Backup] Verified backup successfully created at: {backup_path}", flush=True)
    print(f"[Migration Backup] Pre-migration row counts: {source_counts}", flush=True)
    return backup_path, source_counts


def resolve_or_create_legacy_owner(conn: sqlite3.Connection) -> int:
    """Dynamically resolve or safely insert the reserved legacy owner account.

    Guarantees:
    - Never hardcodes user_id = 1 without verification.
    - If a legacy owner exists, returns its ID.
    - If ID 1 is already taken by a non-system user, allocates a new safe ID (MAX(id) + 1).
    - Sets is_active = 0 (quarantined, impossible login).
    """
    cursor = conn.cursor()

    # Check if a reserved legacy owner already exists
    cursor.execute("SELECT id FROM users WHERE role = 'SYSTEM_RESERVED' OR username = 'system_legacy_owner' ORDER BY id ASC LIMIT 1")
    row = cursor.fetchone()
    if row:
        return row[0]

    # Check if ID 1 is available
    cursor.execute("SELECT id FROM users WHERE id = 1")
    id1_row = cursor.fetchone()
    if not id1_row:
        target_id = 1
    else:
        cursor.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM users")
        target_id = cursor.fetchone()[0]

    cursor.execute("""
        INSERT INTO users (id, username, email, password_hash, role, is_active)
        VALUES (?, 'system_legacy_owner', 'system_legacy_owner@internal.local',
                'DISABLED_ACCOUNT_NO_LOGIN_SYSTEM_ONLY', 'SYSTEM_RESERVED', 0)
    """, (target_id,))

    return target_id


def rollback_database_from_backup(db_path: str, backup_path: str) -> None:
    """Controlled Level 2 recovery: Restore database from verified backup."""
    print(f"[Migration Rollback] Level 2: Restoring database from {backup_path} to {db_path}...", flush=True)
    for ext in ("-wal", "-shm"):
        companion = db_path + ext
        if os.path.exists(companion):
            try:
                os.remove(companion)
            except Exception as e:
                print(f"[Migration Rollback] Warning removing companion {companion}: {e}", flush=True)

    shutil.copy2(backup_path, db_path)
    print("[Migration Rollback] Database restored from backup copy.", flush=True)


def run_migration_v1(db_path: Optional[str] = None) -> Dict[str, Any]:
    """Execute Migration Version 1: Multi-User Architecture.

    Strict Requirements Observed:
    1. Foreign keys disabled OUTSIDE transaction before table rebuilding.
    2. Dynamic resolution of legacy owner ID.
    3. All 7 tables rebuilt so user_id is INTEGER NOT NULL with NO DEFAULT clause.
    4. Exact preservation of existing historical records, IDs, hashes, values, timestamps.
    5. Re-enable foreign keys OUTSIDE transaction after COMMIT, verify PRAGMA foreign_keys == 1,
       and verify PRAGMA foreign_key_check returns zero errors.
    6. Level 1 transactional rollback on error; Level 2 recovery only if database corrupted.
    """
    if db_path is None:
        db_path = get_active_db_path()

    os.makedirs(os.path.dirname(db_path), exist_ok=True)

    # 1. Inspect existing state and check if already applied
    conn = sqlite3.connect(db_path, timeout=30.0)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()

    cursor.execute("SELECT version FROM schema_migrations WHERE version = 1")
    if cursor.fetchone():
        conn.close()
        return {"status": "ALREADY_APPLIED", "version": 1}

    conn.close()

    # 2. Mandatory verified backup
    backup_path, before_counts = create_timestamped_backup(db_path)

    # 3. Open migration connection in autocommit/manual control
    conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    try:
        # TIMING RULE: PRAGMA foreign_keys cannot be changed while a transaction is active.
        # Must execute PRAGMA foreign_keys = OFF outside any transaction!
        cursor.execute("PRAGMA foreign_keys = OFF")
        fk_check = cursor.execute("PRAGMA foreign_keys").fetchone()[0]
        if fk_check != 0:
            raise RuntimeError("Failed to disable foreign keys prior to migration.")

        # Begin immediate transaction
        cursor.execute("BEGIN IMMEDIATE TRANSACTION")

        # A. Create users table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                email TEXT UNIQUE,
                password_hash TEXT,
                role TEXT NOT NULL DEFAULT 'USER',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # B. Dynamically resolve or create legacy owner (never hardcoded, no collisions)
        legacy_user_id = resolve_or_create_legacy_owner(conn)
        print(f"[Migration Engine] Dynamically resolved legacy owner ID: {legacy_user_id}", flush=True)

        # C. Rebuild `bot_settings`: user_id NOT NULL, NO DEFAULT, PK (user_id, key)
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='bot_settings'")
        has_settings = cursor.fetchone() is not None

        cursor.execute("""
            CREATE TABLE bot_settings_new (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, key)
            )
        """)

        if has_settings:
            cursor.execute("""
                INSERT INTO bot_settings_new (user_id, key, value, updated_at)
                SELECT ?, key, value, updated_at
                FROM bot_settings
                WHERE LOWER(key) NOT IN ('private_key', 'priv_key', 'pk', 'secret_key', 'api_auth_token', 'api_token', 'auth_token')
            """, (legacy_user_id,))
            cursor.execute("DROP TABLE bot_settings")

        cursor.execute("ALTER TABLE bot_settings_new RENAME TO bot_settings")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_bot_settings_user ON bot_settings(user_id)")

        # D. Rebuild `portfolio`: user_id NOT NULL, NO DEFAULT, UNIQUE(user_id, chain_id)
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='portfolio'")
        has_portfolio = cursor.fetchone() is not None

        cursor.execute("""
            CREATE TABLE portfolio_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                wallet_address TEXT DEFAULT '',
                chain_id INTEGER DEFAULT 8453,
                eth_balance REAL DEFAULT 0.0,
                weth_balance REAL DEFAULT 0.0,
                usdt_balance REAL DEFAULT 0.0,
                usdc_balance REAL DEFAULT 0.0,
                total_equity_usdt REAL DEFAULT 0.0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, chain_id)
            )
        """)

        if has_portfolio:
            cursor.execute("""
                INSERT INTO portfolio_new (id, user_id, wallet_address, chain_id, eth_balance, weth_balance, usdt_balance, usdc_balance, total_equity_usdt, updated_at)
                SELECT id, ?, wallet_address, chain_id, eth_balance, weth_balance, usdt_balance, usdc_balance, total_equity_usdt, updated_at
                FROM portfolio
            """, (legacy_user_id,))
            cursor.execute("DROP TABLE portfolio")

        cursor.execute("ALTER TABLE portfolio_new RENAME TO portfolio")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_portfolio_user ON portfolio(user_id)")

        # E. Rebuild `trades`: user_id NOT NULL, NO DEFAULT, REFERENCES users(id)
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='trades'")
        has_trades = cursor.fetchone() is not None

        cursor.execute("""
            CREATE TABLE trades_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                tx_hash TEXT NOT NULL,
                chain_id INTEGER DEFAULT 11155111,
                buy_dex TEXT NOT NULL,
                sell_dex TEXT NOT NULL,
                token_pair TEXT DEFAULT 'WETH/USDT',
                amount_in REAL NOT NULL,
                amount_out REAL NOT NULL,
                gross_profit REAL NOT NULL,
                net_profit REAL NOT NULL,
                gas_used INTEGER DEFAULT 0,
                gas_price_gwei REAL DEFAULT 0.0,
                gas_cost_usdt REAL DEFAULT 0.0,
                price_impact REAL DEFAULT 0.0,
                slippage REAL DEFAULT 0.0,
                status TEXT DEFAULT 'CONFIRMED',
                mode TEXT DEFAULT 'MOCK',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                roi REAL DEFAULT 0.0,
                initial_capital REAL DEFAULT 0.0,
                dex_fees REAL DEFAULT 0.0
            )
        """)

        if has_trades:
            # Preserve all 21 columns including roi, initial_capital, dex_fees
            cursor.execute("""
                INSERT INTO trades_new (
                    id, user_id, tx_hash, chain_id, buy_dex, sell_dex, token_pair,
                    amount_in, amount_out, gross_profit, net_profit,
                    gas_used, gas_price_gwei, gas_cost_usdt, price_impact, slippage,
                    status, mode, created_at, roi, initial_capital, dex_fees
                )
                SELECT
                    id, ?, tx_hash, chain_id, buy_dex, sell_dex, token_pair,
                    amount_in, amount_out, gross_profit, net_profit,
                    gas_used, gas_price_gwei, gas_cost_usdt, price_impact, slippage,
                    status, mode, created_at,
                    COALESCE(roi, 0.0), COALESCE(initial_capital, 0.0), COALESCE(dex_fees, 0.0)
                FROM trades
            """, (legacy_user_id,))
            cursor.execute("DROP TABLE trades")

        cursor.execute("ALTER TABLE trades_new RENAME TO trades")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_trades_user_id ON trades(user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_trades_user_mode ON trades(user_id, mode, status)")

        # F. Rebuild `opportunity_log`: user_id NOT NULL, NO DEFAULT, REFERENCES users(id)
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='opportunity_log'")
        has_opp = cursor.fetchone() is not None

        cursor.execute("""
            CREATE TABLE opportunity_log_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                buy_dex TEXT,
                sell_dex TEXT,
                symbol TEXT,
                spread REAL DEFAULT 0.0,
                net_profit REAL DEFAULT 0.0,
                gas_cost_usdt REAL DEFAULT 0.0,
                price_impact_pct REAL DEFAULT 0.0,
                profitable INTEGER DEFAULT 0,
                decision TEXT DEFAULT '',
                scanned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        if has_opp:
            cursor.execute("""
                INSERT INTO opportunity_log_new (
                    id, user_id, buy_dex, sell_dex, symbol, spread, net_profit,
                    gas_cost_usdt, price_impact_pct, profitable, decision, scanned_at
                )
                SELECT
                    id, ?, buy_dex, sell_dex, symbol, spread, net_profit,
                    gas_cost_usdt, price_impact_pct, profitable, decision, scanned_at
                FROM opportunity_log
            """, (legacy_user_id,))
            cursor.execute("DROP TABLE opportunity_log")

        cursor.execute("ALTER TABLE opportunity_log_new RENAME TO opportunity_log")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_opportunity_log_user_id ON opportunity_log(user_id)")

        # G. Rebuild `treasury_withdrawals`: user_id NOT NULL, NO DEFAULT, REFERENCES users(id)
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='treasury_withdrawals'")
        has_with = cursor.fetchone() is not None

        cursor.execute("""
            CREATE TABLE treasury_withdrawals_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                tx_hash TEXT DEFAULT '',
                chain_id INTEGER DEFAULT 11155111,
                token TEXT DEFAULT 'USDT',
                amount REAL NOT NULL,
                recipient_address TEXT NOT NULL,
                status TEXT DEFAULT 'CONFIRMED',
                mode TEXT DEFAULT 'LIVE',
                notes TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        if has_with:
            cursor.execute("""
                INSERT INTO treasury_withdrawals_new (
                    id, user_id, tx_hash, chain_id, token, amount, recipient_address,
                    status, mode, notes, created_at
                )
                SELECT
                    id, ?, tx_hash, chain_id, token, amount, recipient_address,
                    status, mode, notes, created_at
                FROM treasury_withdrawals
            """, (legacy_user_id,))
            cursor.execute("DROP TABLE treasury_withdrawals")

        cursor.execute("ALTER TABLE treasury_withdrawals_new RENAME TO treasury_withdrawals")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_treasury_withdrawals_user_id ON treasury_withdrawals(user_id)")

        # H. Rebuild `treasury_allocations`: user_id NOT NULL, NO DEFAULT, REFERENCES users(id)
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='treasury_allocations'")
        has_alloc = cursor.fetchone() is not None

        cursor.execute("""
            CREATE TABLE treasury_allocations_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                trade_id INTEGER,
                tx_hash TEXT DEFAULT '',
                chain_id INTEGER DEFAULT 11155111,
                token TEXT DEFAULT 'USDT',
                gross_profit REAL DEFAULT 0.0,
                net_profit REAL DEFAULT 0.0,
                trading_capital REAL DEFAULT 0.0,
                reserve REAL DEFAULT 0.0,
                revenue REAL DEFAULT 0.0,
                mode TEXT DEFAULT 'LIVE',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        if has_alloc:
            cursor.execute("""
                INSERT INTO treasury_allocations_new (
                    id, user_id, trade_id, tx_hash, chain_id, token,
                    gross_profit, net_profit, trading_capital, reserve, revenue, mode, created_at
                )
                SELECT
                    id, ?, trade_id, tx_hash, chain_id, token,
                    gross_profit, net_profit, trading_capital, reserve, revenue, mode, created_at
                FROM treasury_allocations
            """, (legacy_user_id,))
            cursor.execute("DROP TABLE treasury_allocations")

        cursor.execute("ALTER TABLE treasury_allocations_new RENAME TO treasury_allocations")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_treasury_allocations_user_id ON treasury_allocations(user_id)")

        # I. Rebuild `risk_ledger`: user_id NOT NULL, NO DEFAULT, REFERENCES users(id)
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='risk_ledger'")
        has_risk = cursor.fetchone() is not None

        cursor.execute("""
            CREATE TABLE risk_ledger_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                trade_id INTEGER,
                tx_hash TEXT NOT NULL,
                chain_id INTEGER DEFAULT 11155111,
                amount_in REAL NOT NULL,
                net_profit REAL NOT NULL,
                mode TEXT NOT NULL DEFAULT 'LIVE',
                status TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        if has_risk:
            cursor.execute("""
                INSERT INTO risk_ledger_new (
                    id, user_id, trade_id, tx_hash, chain_id, amount_in, net_profit, mode, status, created_at
                )
                SELECT
                    id, ?, trade_id, tx_hash, chain_id, amount_in, net_profit, mode, status, created_at
                FROM risk_ledger
            """, (legacy_user_id,))
            cursor.execute("DROP TABLE risk_ledger")

        cursor.execute("ALTER TABLE risk_ledger_new RENAME TO risk_ledger")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_risk_ledger_user_id ON risk_ledger(user_id)")

        # Record migration completion
        cursor.execute("""
            INSERT INTO schema_migrations (version, name, applied_at)
            VALUES (1, '001_multi_user_architecture', CURRENT_TIMESTAMP)
        """)

        # COMMIT the transaction
        cursor.execute("COMMIT")

        # OUTSIDE transaction: Re-enable foreign keys
        cursor.execute("PRAGMA foreign_keys = ON")
        fk_enabled = cursor.execute("PRAGMA foreign_keys").fetchone()[0]
        if fk_enabled != 1:
            raise RuntimeError("PRAGMA foreign_keys verification failed: return value was not 1.")

        # OUTSIDE transaction: Verify foreign key integrity
        cursor.execute("PRAGMA foreign_key_check")
        fk_violations = cursor.fetchall()
        if fk_violations:
            raise RuntimeError(f"Foreign key integrity check failed! Violations: {fk_violations}")

    except Exception as exc:
        print(f"[Migration Engine] ERROR during migration: {exc}", flush=True)
        # LEVEL 1: Transactional rollback
        try:
            cursor.execute("ROLLBACK")
        except Exception as rb_err:
            print(f"[Migration Engine] Transaction rollback note: {rb_err}", flush=True)

        try:
            conn.close()
        except Exception:
            pass

        # Check if database is intact after rollback
        intact = False
        try:
            chk_conn = sqlite3.connect(db_path, timeout=30.0)
            cur = chk_conn.cursor()
            cur.execute("PRAGMA integrity_check")
            chk_res = cur.fetchone()[0]
            chk_conn.close()
            if str(chk_res).lower() == "ok":
                intact = True
                print("[Migration Engine] Level 1 rollback succeeded. Pre-migration database intact.", flush=True)
        except Exception:
            intact = False

        if not intact:
            # LEVEL 2: Controlled recovery from backup
            print("[Migration Engine] Level 1 check failed or file corrupted. Initiating Level 2 recovery...", flush=True)
            rollback_database_from_backup(db_path, backup_path)

        raise RuntimeError(f"Migration failed and was safely rolled back. Original error: {exc}") from exc
    finally:
        try:
            conn.close()
        except Exception:
            pass

    # 4. Verify post-migration integrity and exact row count preservation
    verify_conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        verify_cur = verify_conn.cursor()
        verify_cur.execute("PRAGMA integrity_check")
        integ = verify_cur.fetchone()[0]
        if str(integ).lower() != "ok":
            raise RuntimeError(f"Post-migration integrity check failed: {integ}")

        after_counts = count_all_table_rows(verify_conn)
    finally:
        verify_conn.close()

    # Compare row counts for all pre-existing application tables
    for tbl, cnt in before_counts.items():
        if tbl == "schema_migrations":
            continue
        if tbl not in after_counts:
            raise RuntimeError(f"Pre-existing table '{tbl}' missing after migration!")
        if after_counts[tbl] != cnt:
            raise RuntimeError(
                f"Row count mismatch in table '{tbl}' after migration! "
                f"Before: {cnt}, After: {after_counts[tbl]}"
            )

    print(f"[Migration Engine] Migration Version 1 applied successfully to {db_path}", flush=True)
    print(f"[Migration Engine] Verified row counts preserved: {after_counts}", flush=True)

    return {
        "status": "SUCCESS",
        "version": 1,
        "legacy_user_id": legacy_user_id,
        "backup_path": backup_path,
        "before_counts": before_counts,
        "after_counts": after_counts,
    }


def run_migration_v2(db_path: Optional[str] = None) -> Dict[str, Any]:
    """Execute Migration Version 2: Multi-User Auth, Opaque Sessions, and Rate Limiting.

    - Pre-flight duplicate check on case-insensitive username and non-empty email.
    - Functional unique indexes for username and partial email.
    - Authoritative server-side `user_sessions` table.
    - Transaction-safe `login_attempt_reservations` ledger.
    - Atomic `registration_rate_limits` table.
    - Records version 2 in schema_migrations.
    """
    if db_path is None:
        db_path = get_active_db_path()

    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)

    # 1. Ensure v1 is applied first
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'")
        if not cursor.fetchone():
            conn.close()
            run_migration_v1(db_path)
            conn = sqlite3.connect(db_path, timeout=30.0)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

        cursor.execute("SELECT MAX(version) FROM schema_migrations")
        current_ver = cursor.fetchone()[0] or 0
        if current_ver >= 2:
            return {"status": "ALREADY_APPLIED", "version": current_ver}
        if current_ver < 1:
            conn.close()
            run_migration_v1(db_path)
            conn = sqlite3.connect(db_path, timeout=30.0)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

        # 2. Pre-flight check for duplicate case-insensitive usernames
        cursor.execute("""
            SELECT LOWER(username), COUNT(*)
            FROM users
            GROUP BY LOWER(username)
            HAVING COUNT(*) > 1
        """)
        dup_users = cursor.fetchall()
        if dup_users:
            dup_list = [f"'{r[0]}' ({r[1]} records)" for r in dup_users]
            raise RuntimeError(
                f"MigrationCollisionError: Pre-flight check failed! Found case-insensitive duplicate usernames in users table: "
                f"{', '.join(dup_list)}. Migration halted safely without altering any data."
            )

        # 3. Pre-flight check for duplicate case-insensitive non-empty emails
        cursor.execute("""
            SELECT LOWER(email), COUNT(*)
            FROM users
            WHERE email IS NOT NULL AND TRIM(email) != ''
            GROUP BY LOWER(email)
            HAVING COUNT(*) > 1
        """)
        dup_emails = cursor.fetchall()
        if dup_emails:
            dup_list = [f"'{r[0]}' ({r[1]} records)" for r in dup_emails]
            raise RuntimeError(
                f"MigrationCollisionError: Pre-flight check failed! Found case-insensitive duplicate non-empty emails in users table: "
                f"{', '.join(dup_list)}. Migration halted safely without altering any data."
            )

        # 4. Apply Schema Additions within an immediate transaction
        cursor.execute("BEGIN IMMEDIATE TRANSACTION")

        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username_nocase ON users(username COLLATE NOCASE)")
        cursor.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_nocase 
            ON users(email COLLATE NOCASE) 
            WHERE email IS NOT NULL AND email != ''
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                session_token_hash TEXT UNIQUE NOT NULL,
                ip_hash TEXT NOT NULL,
                user_agent TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_activity TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP NOT NULL
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_sessions_token_hash ON user_sessions(session_token_hash)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_sessions_user_id ON user_sessions(user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_sessions_expires_at ON user_sessions(expires_at)")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS login_attempt_reservations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reservation_id TEXT UNIQUE NOT NULL,
                ip_hash TEXT NOT NULL,
                user_hash TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP NOT NULL
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_lar_ip_status ON login_attempt_reservations(ip_hash, status, created_at)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_lar_pair_status ON login_attempt_reservations(ip_hash, user_hash, status, created_at)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_lar_reservation_id ON login_attempt_reservations(reservation_id)")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS registration_rate_limits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ip_hash TEXT UNIQUE NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 1,
                first_attempt_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_attempt_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                blocked_until TIMESTAMP
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_reg_limits_ip ON registration_rate_limits(ip_hash)")

        cursor.execute("INSERT INTO schema_migrations (version, name) VALUES (2, 'v2_multi_user_auth_sessions_reservations')")
        conn.commit()

        # Verify integrity
        cursor.execute("PRAGMA integrity_check")
        integ = cursor.fetchone()[0]
        if str(integ).lower() != "ok":
            raise RuntimeError(f"Post-migration v2 integrity check failed: {integ}")

        print(f"[Migration Engine] Migration Version 2 applied successfully to {db_path}", flush=True)
        return {"status": "SUCCESS", "version": 2}

    except Exception:
        try:
            cursor.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass


def run_migration_v3(db_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Migration Version 3:
    - Creates `user_api_keys` table for platform-issued per-user API keys
    - Records schema_migrations version 3 idempotently
    """
    if db_path is None:
        db_path = get_active_db_path()

    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)

    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'")
        has_migrations = bool(cursor.fetchone())
        current_ver = 0
        if has_migrations:
            cursor.execute("SELECT MAX(version) FROM schema_migrations")
            current_ver = cursor.fetchone()[0] or 0

        if current_ver >= 3:
            return {"status": "ALREADY_APPLIED", "version": current_ver}

        if current_ver < 2:
            conn.close()
            run_migration_v2(db_path)
            conn = sqlite3.connect(db_path, timeout=30.0)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

        cursor.execute("BEGIN IMMEDIATE TRANSACTION")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_api_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                label TEXT NOT NULL,
                key_prefix TEXT NOT NULL,
                key_hash TEXT NOT NULL UNIQUE,
                scopes TEXT NOT NULL DEFAULT 'read,trade',
                created_at TEXT NOT NULL,
                last_used_at TEXT,
                revoked_at TEXT,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_api_keys_user_id ON user_api_keys(user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_api_keys_hash ON user_api_keys(key_hash)")
        cursor.execute("INSERT INTO schema_migrations (version, name) VALUES (3, 'v3_platform_user_api_keys')")
        conn.commit()

        cursor.execute("PRAGMA integrity_check")
        integ = cursor.fetchone()[0]
        if str(integ).lower() != "ok":
            raise RuntimeError(f"Post-migration v3 integrity check failed: {integ}")

        print(f"[Migration Engine] Migration Version 3 applied successfully to {db_path}", flush=True)
        return {"status": "SUCCESS", "version": 3}

    except Exception:
        try:
            cursor.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass


if __name__ == "__main__":
    db = get_active_db_path()
    print(f"Executing migration on: {db}")
    res1 = run_migration_v1(db)
    print("Migration v1 Output:", res1)
    res2 = run_migration_v2(db)
    print("Migration v2 Output:", res2)
    res3 = run_migration_v3(db)
    print("Migration v3 Output:", res3)

