"""Comprehensive Multi-User Database Migration & Isolation Test Suite.

Verifies:
1. Foreign key enforcement on every connection.
2. Direct raw SQL inserts without user_id fail with NOT NULL constraint error.
3. All database.py methods reject missing, None, or non-positive user_id with ValueError.
4. Dynamic legacy owner ID resolution (never hardcoded, never overwrites).
5. Exact preservation of existing data across all 7 tables during migration.
6. Legacy owner quarantined (is_active = 0, role = SYSTEM_RESERVED, impossible hash).
7. Cross-user isolation: trades, profit, win rate, PnL summaries.
8. Cross-user isolation: daily loss limit calculations in risk_ledger.
9. Cross-user isolation: bot_settings per user with identical keys.
10. Cross-user isolation: non-custodial portfolio balances per user and chain.
11. Cross-user isolation: treasury withdrawals and withdrawable profit.
12. Cross-user isolation: delete_all_trades strictly scoped to target user.
13. JSON backup and restore safety (restores to legacy owner, never active users).
14. WAL checkpointing and rollback hierarchy (Level 1 rollback and Level 2 recovery).
15. Fresh database creation with complete multi-user schema.
"""

import os
import sys
import sqlite3
import tempfile
import shutil
import pytest
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import config
import database
from migrations import (
    create_timestamped_backup,
    run_migration_v1,
    resolve_or_create_legacy_owner,
    count_all_table_rows,
    rollback_database_from_backup
)


@pytest.fixture
def temp_db(monkeypatch):
    """Create an isolated temporary SQLite database for testing."""
    tmp_dir = tempfile.mkdtemp(prefix="dex_test_db_")
    db_file = os.path.join(tmp_dir, "test_trades.db")
    monkeypatch.setattr(config, "DATABASE_NAME", db_file)
    monkeypatch.setattr(config, "DATA_DIR", tmp_dir)
    monkeypatch.setattr(database, "DATABASE_NAME", db_file)
    yield db_file
    try:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception:
        pass


def create_legacy_schema_db(db_path: str):
    """Seed a test database with the exact legacy (Phase 1) single-user schema."""
    conn = sqlite3.connect(db_path)
    c = conn.cursor()
    c.execute("PRAGMA journal_mode = WAL")

    # Legacy trades table (no user_id)
    c.execute("""
        CREATE TABLE trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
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

    # Legacy portfolio table (id DEFAULT 1, no user_id)
    c.execute("""
        CREATE TABLE portfolio (
            id INTEGER PRIMARY KEY DEFAULT 1,
            wallet_address TEXT DEFAULT '',
            chain_id INTEGER DEFAULT 11155111,
            eth_balance REAL DEFAULT 0.0,
            weth_balance REAL DEFAULT 0.0,
            usdt_balance REAL DEFAULT 0.0,
            usdc_balance REAL DEFAULT 0.0,
            total_equity_usdt REAL DEFAULT 0.0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Legacy bot_settings table (key PK, no user_id)
    c.execute("""
        CREATE TABLE bot_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Legacy opportunity_log table (no user_id)
    c.execute("""
        CREATE TABLE opportunity_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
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

    # Legacy treasury_withdrawals table (no user_id)
    c.execute("""
        CREATE TABLE treasury_withdrawals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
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

    # Legacy treasury_allocations table (no user_id)
    c.execute("""
        CREATE TABLE treasury_allocations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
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

    # Legacy risk_ledger table (no user_id)
    c.execute("""
        CREATE TABLE risk_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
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

    # Seed legacy sample records
    c.execute("""
        INSERT INTO trades (id, tx_hash, amount_in, amount_out, gross_profit, net_profit, buy_dex, sell_dex, mode, status, roi)
        VALUES (101, '0xaaa111', 100.0, 105.0, 5.0, 4.5, 'Uniswap_V2', 'SushiSwap_V2', 'LIVE', 'CONFIRMED', 4.5)
    """)
    c.execute("""
        INSERT INTO risk_ledger (id, trade_id, tx_hash, amount_in, net_profit, mode, status)
        VALUES (201, 101, '0xaaa111', 100.0, 4.5, 'LIVE', 'CONFIRMED')
    """)
    c.execute("""
        INSERT INTO treasury_allocations (id, trade_id, tx_hash, net_profit, trading_capital, reserve, revenue, mode)
        VALUES (301, 101, '0xaaa111', 4.5, 2.7, 0.9, 0.9, 'LIVE')
    """)
    c.execute("""
        INSERT INTO treasury_withdrawals (id, tx_hash, amount, recipient_address, status, mode)
        VALUES (401, '0xbbb222', 10.0, '0x1111111111111111111111111111111111111111', 'CONFIRMED', 'LIVE')
    """)
    c.execute("""
        INSERT INTO bot_settings (key, value) VALUES ('trade_amount', '25.0')
    """)
    c.execute("""
        INSERT INTO portfolio (id, wallet_address, chain_id, eth_balance, total_equity_usdt)
        VALUES (1, '0x9999999999999999999999999999999999999999', 8453, 1.5, 4500.0)
    """)
    c.execute("""
        INSERT INTO opportunity_log (id, buy_dex, sell_dex, spread, net_profit)
        VALUES (501, 'Uniswap_V2', 'SushiSwap_V2', 1.5, 4.5)
    """)

    conn.commit()
    conn.close()


# ============================================================
# TEST CASES
# ============================================================

def test_foreign_key_timing_and_enforcement(temp_db):
    """Test 1: Verify PRAGMA foreign_keys is active and rejects invalid user_id."""
    run_migration_v1(temp_db)
    conn = database.get_connection()
    c = conn.cursor()

    c.execute("PRAGMA foreign_keys")
    fk_active = c.fetchone()[0]
    assert fk_active == 1, "Foreign key enforcement must be active."

    # Inserting trade with non-existent user_id must fail via foreign key
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("""
            INSERT INTO trades (
                user_id, tx_hash, buy_dex, sell_dex, amount_in, amount_out, gross_profit, net_profit
            ) VALUES (99999, '0xdead', 'Uni', 'Sushi', 10.0, 11.0, 1.0, 0.9)
        """)
    conn.close()


def test_schema_rejects_inserts_without_user_id(temp_db):
    """Test 2: Raw SQL insert without user_id fails with NOT NULL error on all 7 tables."""
    run_migration_v1(temp_db)
    conn = database.get_connection()
    c = conn.cursor()

    # 1. trades
    with pytest.raises(sqlite3.IntegrityError, match="NOT NULL constraint failed.*user_id"):
        c.execute("INSERT INTO trades (tx_hash, buy_dex, sell_dex, amount_in, amount_out, gross_profit, net_profit) VALUES ('0x1', 'A', 'B', 1, 2, 1, 1)")

    # 2. portfolio
    with pytest.raises(sqlite3.IntegrityError, match="NOT NULL constraint failed.*user_id"):
        c.execute("INSERT INTO portfolio (wallet_address, chain_id) VALUES ('0x1', 8453)")

    # 3. bot_settings
    with pytest.raises(sqlite3.IntegrityError, match="NOT NULL constraint failed.*user_id"):
        c.execute("INSERT INTO bot_settings (key, value) VALUES ('k', 'v')")

    # 4. opportunity_log
    with pytest.raises(sqlite3.IntegrityError, match="NOT NULL constraint failed.*user_id"):
        c.execute("INSERT INTO opportunity_log (buy_dex, sell_dex) VALUES ('A', 'B')")

    # 5. treasury_withdrawals
    with pytest.raises(sqlite3.IntegrityError, match="NOT NULL constraint failed.*user_id"):
        c.execute("INSERT INTO treasury_withdrawals (amount, recipient_address) VALUES (10, '0x1')")

    # 6. treasury_allocations
    with pytest.raises(sqlite3.IntegrityError, match="NOT NULL constraint failed.*user_id"):
        c.execute("INSERT INTO treasury_allocations (net_profit) VALUES (10)")

    # 7. risk_ledger
    with pytest.raises(sqlite3.IntegrityError, match="NOT NULL constraint failed.*user_id"):
        c.execute("INSERT INTO risk_ledger (tx_hash, amount_in, net_profit, status) VALUES ('0x1', 10, 1, 'CONFIRMED')")

    conn.close()


def test_database_methods_reject_missing_or_none_user_id(temp_db):
    """Test 3: database.py methods reject missing, None, boolean, string, float, zero, or negative user_id."""
    run_migration_v1(temp_db)

    # 1. Direct validation tests on _validate_user_id
    # Booleans (must NEVER be treated as integers 1 or 0)
    with pytest.raises(ValueError, match="positive integer"):
        database._validate_user_id(True)
    with pytest.raises(ValueError, match="positive integer"):
        database._validate_user_id(False)

    # None
    with pytest.raises(ValueError, match="user_id is required"):
        database._validate_user_id(None)

    # Strings
    with pytest.raises(ValueError, match="positive integer"):
        database._validate_user_id("1")
    with pytest.raises(ValueError, match="positive integer"):
        database._validate_user_id("admin")

    # Floats
    with pytest.raises(ValueError, match="positive integer"):
        database._validate_user_id(1.0)
    with pytest.raises(ValueError, match="positive integer"):
        database._validate_user_id(0.5)

    # Zero and Negative
    with pytest.raises(ValueError, match="positive integer"):
        database._validate_user_id(0)
    with pytest.raises(ValueError, match="positive integer"):
        database._validate_user_id(-1)
    with pytest.raises(ValueError, match="positive integer"):
        database._validate_user_id(-999)

    # Valid positive integers
    assert database._validate_user_id(1) == 1
    assert database._validate_user_id(42) == 42
    assert database._validate_user_id(1000) == 1000

    # 2. Method-level enforcement
    # Missing user_id (TypeError in python if keyword-only argument is omitted)
    with pytest.raises((TypeError, ValueError)):
        database.save_trade({"amount_in": 10.0, "net_profit": 1.0})

    # user_id = True (boolean rejection at method level)
    with pytest.raises(ValueError, match="positive integer"):
        database.save_trade({"amount_in": 10.0, "net_profit": 1.0}, user_id=True)

    # user_id = "1" (string rejection at method level)
    with pytest.raises(ValueError, match="positive integer"):
        database.save_trade({"amount_in": 10.0, "net_profit": 1.0}, user_id="1")

    # user_id = None
    with pytest.raises(ValueError, match="user_id is required"):
        database.save_trade({"amount_in": 10.0, "net_profit": 1.0}, user_id=None)

    # user_id <= 0
    with pytest.raises(ValueError, match="positive integer"):
        database.save_trade({"amount_in": 10.0, "net_profit": 1.0}, user_id=0)

    with pytest.raises(ValueError, match="user_id is required"):
        database.get_all_trades(user_id=None)

    with pytest.raises(ValueError, match="user_id is required"):
        database.get_total_profit(user_id=None)

    with pytest.raises(ValueError, match="user_id is required"):
        database.get_today_live_profit(user_id=None)

    with pytest.raises(ValueError, match="user_id is required"):
        database.load_all_bot_settings(user_id=None)

    with pytest.raises(ValueError, match="user_id is required"):
        database.save_bot_setting("k", "v", user_id=None)

    with pytest.raises(ValueError, match="user_id is required"):
        database.delete_all_trades(user_id=None)

    with pytest.raises(ValueError, match="user_id is required"):
        database.get_treasury_withdrawals(user_id=None)

    with pytest.raises(ValueError, match="user_id is required"):
        database.get_treasury_allocations(user_id=None)

    with pytest.raises(ValueError, match="user_id is required"):
        database.get_treasury_withdrawal_by_tx("0xabc", user_id=None)


def test_dynamic_legacy_owner_resolution(temp_db):
    """Test 4: Legacy owner dynamically resolves without collision even if ID 1 is already taken."""
    conn = sqlite3.connect(temp_db)
    conn.execute("""
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE,
            email TEXT,
            password_hash TEXT,
            role TEXT DEFAULT 'USER',
            is_active INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # Pre-occupy ID 1 with a regular user
    conn.execute("INSERT INTO users (id, username, email) VALUES (1, 'alice', 'alice@example.com')")
    conn.commit()

    legacy_id = resolve_or_create_legacy_owner(conn)
    assert legacy_id != 1, "Must not overwrite existing user at ID 1"
    assert legacy_id > 1

    # Verify alice is unchanged
    row = conn.execute("SELECT username, email, is_active FROM users WHERE id = 1").fetchone()
    assert row[0] == "alice"
    assert row[2] == 1

    # Verify legacy owner is quarantined
    owner_row = conn.execute("SELECT username, role, is_active FROM users WHERE id = ?", (legacy_id,)).fetchone()
    assert owner_row[0] == "system_legacy_owner"
    assert owner_row[1] == "SYSTEM_RESERVED"
    assert owner_row[2] == 0
    conn.close()


def test_migration_preserves_existing_legacy_data(temp_db):
    """Test 5: Migration preserves 100% of rows, columns, IDs, financial values, and risk ledger links."""
    create_legacy_schema_db(temp_db)

    # Inspect pre-migration counts
    pre_conn = sqlite3.connect(temp_db)
    before_counts = count_all_table_rows(pre_conn)
    pre_conn.close()

    result = run_migration_v1(temp_db)
    assert result["status"] == "SUCCESS"
    legacy_id = result["legacy_user_id"]

    post_conn = database.get_connection()
    c = post_conn.cursor()

    # Verify row counts match
    after_counts = count_all_table_rows(post_conn)
    for tbl, count in before_counts.items():
        assert after_counts[tbl] == count, f"Count mismatch for {tbl}"

    # Verify trades row preserved
    trade = c.execute("SELECT * FROM trades WHERE id = 101").fetchone()
    assert trade["user_id"] == legacy_id
    assert trade["tx_hash"] == "0xaaa111"
    assert trade["amount_in"] == 100.0
    assert trade["net_profit"] == 4.5
    assert trade["roi"] == 4.5

    # Verify risk_ledger preserved and still linked to trade_id = 101
    risk = c.execute("SELECT * FROM risk_ledger WHERE id = 201").fetchone()
    assert risk["user_id"] == legacy_id
    assert risk["trade_id"] == 101
    assert risk["net_profit"] == 4.5

    # Verify treasury allocation preserved
    alloc = c.execute("SELECT * FROM treasury_allocations WHERE id = 301").fetchone()
    assert alloc["user_id"] == legacy_id
    assert alloc["trade_id"] == 101
    assert alloc["trading_capital"] == 2.7

    # Verify treasury withdrawal preserved
    withdrawal = c.execute("SELECT * FROM treasury_withdrawals WHERE id = 401").fetchone()
    assert withdrawal["user_id"] == legacy_id
    assert withdrawal["amount"] == 10.0

    # Verify bot_settings preserved
    setting = c.execute("SELECT * FROM bot_settings WHERE user_id = ? AND key = 'trade_amount'", (legacy_id,)).fetchone()
    assert setting["value"] == "25.0"

    # Verify portfolio preserved
    portfolio = c.execute("SELECT * FROM portfolio WHERE user_id = ? AND chain_id = 8453", (legacy_id,)).fetchone()
    assert portfolio["eth_balance"] == 1.5

    # Verify opportunity_log preserved
    opp = c.execute("SELECT * FROM opportunity_log WHERE id = 501").fetchone()
    assert opp["user_id"] == legacy_id
    assert opp["spread"] == 1.5

    post_conn.close()


def test_legacy_owner_quarantined(temp_db):
    """Test 6: Legacy owner has is_active=0, role=SYSTEM_RESERVED, and impossible login password."""
    create_legacy_schema_db(temp_db)
    res = run_migration_v1(temp_db)
    legacy_id = res["legacy_user_id"]

    conn = database.get_connection()
    c = conn.cursor()
    user = c.execute("SELECT * FROM users WHERE id = ?", (legacy_id,)).fetchone()
    assert user["is_active"] == 0
    assert user["role"] == "SYSTEM_RESERVED"
    assert "NO_LOGIN" in user["password_hash"]
    conn.close()


def test_cross_user_isolation_trades_and_pnl(temp_db):
    """Test 7: User 2 and User 3 have completely isolated trades, counts, and PnL summaries."""
    run_migration_v1(temp_db)
    conn = database.get_connection()
    # Create User 2 and User 3
    conn.execute("INSERT INTO users (id, username, email) VALUES (2, 'user2', 'user2@example.com')")
    conn.execute("INSERT INTO users (id, username, email) VALUES (3, 'user3', 'user3@example.com')")
    conn.commit()
    conn.close()

    # User 2 logs 2 trades with $100 total net profit
    database.save_trade({"tx_hash": "0xu2_1", "amount_in": 1000.0, "net_profit": 60.0, "mode": "LIVE", "status": "CONFIRMED"}, user_id=2)
    database.save_trade({"tx_hash": "0xu2_2", "amount_in": 1000.0, "net_profit": 40.0, "mode": "LIVE", "status": "CONFIRMED"}, user_id=2)

    # User 3 logs 1 trade with -$50.0 net loss
    database.save_trade({"tx_hash": "0xu3_1", "amount_in": 500.0, "net_profit": -50.0, "mode": "LIVE", "status": "CONFIRMED"}, user_id=3)

    # User 2 checks
    u2_trades = database.get_all_trades(user_id=2)
    assert len(u2_trades) == 2
    assert database.get_total_trades(user_id=2) == 2
    assert database.get_total_profit(user_id=2) == 100.0

    u2_pnl = database.get_live_pnl_summary(user_id=2)
    assert u2_pnl["total_trades"] == 2
    assert u2_pnl["winning_trades"] == 2
    assert u2_pnl["total_net_profit"] == 100.0

    # User 3 checks
    u3_trades = database.get_all_trades(user_id=3)
    assert len(u3_trades) == 1
    assert database.get_total_trades(user_id=3) == 1
    assert database.get_total_profit(user_id=3) == -50.0

    u3_pnl = database.get_live_pnl_summary(user_id=3)
    assert u3_pnl["total_trades"] == 1
    assert u3_pnl["winning_trades"] == 0
    assert u3_pnl["total_net_profit"] == -50.0


def test_cross_user_isolation_daily_loss(temp_db):
    """Test 8: User 3 incurring daily loss does not affect User 2's daily profit calculation."""
    run_migration_v1(temp_db)
    conn = database.get_connection()
    conn.execute("INSERT INTO users (id, username) VALUES (2, 'user2')")
    conn.execute("INSERT INTO users (id, username) VALUES (3, 'user3')")
    conn.commit()
    conn.close()

    # User 3 incurs a $50 loss today
    database.save_trade({"tx_hash": "0xloss", "amount_in": 100.0, "net_profit": -50.0, "mode": "LIVE", "status": "CONFIRMED"}, user_id=3)

    assert database.get_today_live_profit(user_id=3) == -50.0
    assert database.get_today_live_profit(user_id=2) == 0.0, "User 2 daily profit must be 0.0"


def test_cross_user_isolation_settings(temp_db):
    """Test 9: Users have independent settings with identical keys without collisions."""
    run_migration_v1(temp_db)
    conn = database.get_connection()
    conn.execute("INSERT INTO users (id, username) VALUES (2, 'user2'), (3, 'user3')")
    conn.commit()
    conn.close()

    database.save_bot_setting("trade_amount", 5.0, user_id=2)
    database.save_bot_setting("trade_amount", 50.0, user_id=3)

    database.save_bot_setting("slippage_pct", 0.5, user_id=2)
    database.save_bot_setting("slippage_pct", 1.5, user_id=3)

    assert database.get_bot_setting("trade_amount", user_id=2) == 5.0
    assert database.get_bot_setting("trade_amount", user_id=3) == 50.0

    assert database.get_bot_setting("slippage_pct", user_id=2) == 0.5
    assert database.get_bot_setting("slippage_pct", user_id=3) == 1.5


def test_cross_user_isolation_portfolio(temp_db):
    """Test 10: Users have independent portfolio balances on the same chain."""
    run_migration_v1(temp_db)
    conn = database.get_connection()
    conn.execute("INSERT INTO users (id, username) VALUES (2, 'user2'), (3, 'user3')")
    conn.commit()
    conn.close()

    database.save_user_portfolio(user_id=2, data={"chain_id": 8453, "eth_balance": 3.0, "total_equity_usdt": 9000.0})
    database.save_user_portfolio(user_id=3, data={"chain_id": 8453, "eth_balance": 0.5, "total_equity_usdt": 1500.0})

    p2 = database.get_user_portfolio(user_id=2, chain_id=8453)
    p3 = database.get_user_portfolio(user_id=3, chain_id=8453)

    assert p2["eth_balance"] == 3.0
    assert p2["total_equity_usdt"] == 9000.0

    assert p3["eth_balance"] == 0.5
    assert p3["total_equity_usdt"] == 1500.0


def test_cross_user_isolation_treasury(temp_db):
    """Test 11: Treasury withdrawals and withdrawable profits are strictly isolated."""
    run_migration_v1(temp_db)
    conn = database.get_connection()
    conn.execute("INSERT INTO users (id, username) VALUES (2, 'user2'), (3, 'user3')")
    conn.commit()
    conn.close()

    # User 2 makes a $100 profitable trade and withdraws $30
    database.save_trade({"tx_hash": "0xprofit", "amount_in": 100.0, "net_profit": 100.0, "mode": "LIVE", "status": "CONFIRMED"}, user_id=2)
    fake_tx = "0x" + "a" * 64
    database.record_treasury_withdrawal({
        "tx_hash": fake_tx,
        "amount": 30.0,
        "recipient_address": "0x2222222222222222222222222222222222222222",
        "status": "CONFIRMED",
        "mode": "LIVE"
    }, user_id=2)

    assert database.get_total_withdrawn(user_id=2) == 30.0
    assert database.get_withdrawable_profit(user_id=2) == 70.0
    assert len(database.get_treasury_withdrawals(user_id=2)) == 1

    # User 3 has zero trades and zero withdrawals
    assert database.get_total_withdrawn(user_id=3) == 0.0
    assert database.get_withdrawable_profit(user_id=3) == 0.0
    assert len(database.get_treasury_withdrawals(user_id=3)) == 0


def test_cross_user_isolation_deletion(temp_db):
    """Test 12: delete_all_trades deletes only target user's records."""
    run_migration_v1(temp_db)
    conn = database.get_connection()
    conn.execute("INSERT INTO users (id, username) VALUES (2, 'user2'), (3, 'user3')")
    conn.commit()
    conn.close()

    database.save_trade({"tx_hash": "0xu2", "amount_in": 10.0, "net_profit": 1.0}, user_id=2)
    database.save_trade({"tx_hash": "0xu3", "amount_in": 10.0, "net_profit": 2.0}, user_id=3)

    deleted = database.delete_all_trades(user_id=2)
    assert deleted == 1

    assert len(database.get_all_trades(user_id=2)) == 0
    assert len(database.get_all_trades(user_id=3)) == 1, "User 3 trades must remain intact"


def test_json_backup_restore_safety(temp_db):
    """Test 13: Restoring JSON backup attributes records to legacy owner, never active users."""
    run_migration_v1(temp_db)
    conn = database.get_connection()
    conn.execute("INSERT INTO users (id, username) VALUES (2, 'active_user')")
    conn.commit()
    conn.close()

    import json
    backup_file = os.path.join(os.path.dirname(temp_db), "sample_backup.json")
    sample_trades = [
        {"tx_hash": "0xrestored1", "amount_in": 50.0, "net_profit": 5.0, "mode": "MOCK", "status": "CONFIRMED"},
        {"tx_hash": "0xrestored2", "amount_in": 75.0, "net_profit": 7.5, "mode": "MOCK", "status": "CONFIRMED"},
    ]
    with open(backup_file, "w") as f:
        json.dump(sample_trades, f)

    # 1. Attempting to restore to an active user ID must be strictly rejected
    with pytest.raises(ValueError, match="Legacy historical records can only be restored to the reserved legacy owner"):
        database.restore_trades_from_json_backup(backup_file, target_user_id=2)

    # 2. Attempting to restore to an arbitrary unknown user ID must also be rejected
    with pytest.raises(ValueError, match="Legacy historical records can only be restored to the reserved legacy owner"):
        database.restore_trades_from_json_backup(backup_file, target_user_id=999)

    # Active user 2 must still have 0 trades
    assert len(database.get_all_trades(user_id=2)) == 0

    # 3. Default restore without target_user_id restores strictly to legacy owner
    count = database.restore_trades_from_json_backup(backup_file)
    assert count == 2

    # Active user 2 must STILL have 0 trades
    assert len(database.get_all_trades(user_id=2)) == 0

    # Resolved legacy owner must have the 2 trades
    chk_conn = database.get_connection()
    legacy_id = resolve_or_create_legacy_owner(chk_conn)
    chk_conn.close()

    legacy_trades = database.get_all_trades(user_id=legacy_id)
    assert len(legacy_trades) == 2

    # 4. Explicitly passing target_user_id matching the resolved legacy owner is accepted
    count2 = database.restore_trades_from_json_backup(backup_file, target_user_id=legacy_id)
    assert count2 == 2

    # Active user 2 still has 0 trades
    assert len(database.get_all_trades(user_id=2)) == 0
    assert len(database.get_all_trades(user_id=legacy_id)) == 4


def test_wal_checkpoint_and_rollback_hierarchy(temp_db):
    """Test 14: Level 1 rollback succeeds and leaves original database valid."""
    create_legacy_schema_db(temp_db)

    # 1. Create a verified backup
    backup_path, before_counts = create_timestamped_backup(temp_db)
    assert os.path.exists(backup_path)

    # 2. Simulate migration failure mid-transaction
    conn = sqlite3.connect(temp_db)
    conn.execute("BEGIN IMMEDIATE TRANSACTION")
    conn.execute("CREATE TABLE temp_fail_test (id INT)")
    # Force a rollback
    conn.rollback()
    conn.close()

    # 3. Verify integrity of pre-migration database after rollback
    chk = sqlite3.connect(temp_db)
    cur = chk.cursor()
    cur.execute("PRAGMA integrity_check")
    assert cur.fetchone()[0] == "ok"
    after_counts = count_all_table_rows(chk)
    assert before_counts == after_counts
    chk.close()

    # 4. Test Level 2 recovery: simulate database corruption and restore from backup
    with open(temp_db, "wb") as f:
        f.write(b"CORRUPTED_DATABASE_CONTENT")

    rollback_database_from_backup(temp_db, backup_path)

    # Verify restored database is healthy
    rec_conn = sqlite3.connect(temp_db)
    rec_cur = rec_conn.cursor()
    rec_cur.execute("PRAGMA integrity_check")
    assert rec_cur.fetchone()[0] == "ok"
    rec_counts = count_all_table_rows(rec_conn)
    assert rec_counts == before_counts
    rec_conn.close()

    # Verify backup was not deleted or altered
    assert os.path.exists(backup_path)


def test_fresh_database_creation(temp_db):
    """Test 15: Running migration on a fresh database creates complete multi-user schema."""
    res = run_migration_v1(temp_db)
    assert res["status"] == "SUCCESS"

    conn = database.get_connection()
    c = conn.cursor()
    c.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = {r[0] for r in c.fetchall()}
    expected = {
        "schema_migrations", "users", "bot_settings", "portfolio",
        "trades", "opportunity_log", "treasury_withdrawals",
        "treasury_allocations", "risk_ledger"
    }
    assert expected.issubset(tables)

    # Verify idempotency
    res2 = run_migration_v1(temp_db)
    assert res2["status"] == "ALREADY_APPLIED"
    conn.close()
