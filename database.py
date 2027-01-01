"""100% Decentralized Multi-User Database Module.

Stores DEX trade history, on-chain execution details (tx hash, gas, price impact),
non-custodial portfolio balances, and engine configuration settings with strict
multi-tenant user isolation.
Completely free of centralized exchange dependencies.
"""
import os
import sqlite3
import json
import hashlib
import hmac
import secrets
import threading
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional, Tuple

import config
from config import DATABASE_NAME, BACKUP_JSON_PATH

os.makedirs(os.path.dirname(DATABASE_NAME), exist_ok=True)


def utc_now_iso() -> str:
    """Return canonical UTC ISO-8601 timestamp with millisecond precision and trailing 'Z'."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def utc_now_ms() -> int:
    """Return current UTC epoch time in integer milliseconds."""
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _validate_user_id(user_id: Any) -> int:
    """Enforce explicit, non-null positive integer user ID without default or unscoped bypass."""
    if user_id is None:
        raise ValueError("user_id is required; unscoped database operations are strictly forbidden.")
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise ValueError(f"user_id must be a positive integer, got: {repr(user_id)}")
    return user_id


_DB_INIT_LOCK = threading.Lock()
_WAL_INITIALIZED_PATHS: set = set()
_SPREAD_LOGS_SCHEMA_VERIFIED_PATHS: set = set()


def _resolve_db_path_key(target_db: str) -> str:
    try:
        return os.path.abspath(str(target_db or DATABASE_NAME))
    except Exception:
        return str(target_db or DATABASE_NAME)


def get_connection():
    """Establish SQLite database connection with active foreign key enforcement and WAL mode."""
    target_db = getattr(config, "DATABASE_NAME", DATABASE_NAME)
    db_key = _resolve_db_path_key(target_db)
    conn = sqlite3.connect(target_db, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    if db_key not in _WAL_INITIALIZED_PATHS:
        with _DB_INIT_LOCK:
            if db_key not in _WAL_INITIALIZED_PATHS:
                try:
                    mode_row = conn.execute("PRAGMA journal_mode = WAL").fetchone()
                    if mode_row and str(mode_row[0]).lower() == "wal":
                        _WAL_INITIALIZED_PATHS.add(db_key)
                except Exception:
                    pass
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA cache_size = -8000")
    conn.execute("PRAGMA foreign_keys = ON")
    fk_status = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    if fk_status != 1:
        conn.close()
        raise RuntimeError("SQLite foreign key enforcement could not be enabled.")
    return conn


def create_database():
    """Ensure multi-user database schema exists and migrations are up to date."""
    from migrations import run_migration_v1, run_migration_v2, run_migration_v3
    target_db = getattr(config, "DATABASE_NAME", DATABASE_NAME)
    run_migration_v1(target_db)
    run_migration_v2(target_db)
    run_migration_v3(target_db)
    ensure_spread_logs_table()


def scrub_legacy_private_keys() -> int:
    """Permanently delete any legacy plaintext private keys or API tokens from SQLite without reading or logging them."""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM bot_settings WHERE LOWER(key) IN ('private_key', 'priv_key', 'pk', 'secret_key', 'api_auth_token', 'api_token', 'auth_token')")
        affected = cursor.rowcount
        conn.commit()
        conn.close()
        return max(0, affected)
    except Exception:
        return 0


# ============================================================
# BOT SETTINGS (SCOPED TO user_id)
# ============================================================

def save_bot_setting(key: str, value: Any, *, user_id: int):
    """Save setting strictly for the specified user_id. Overwriting other users' settings is impossible."""
    uid = _validate_user_id(user_id)
    k_lower = str(key).lower()
    if k_lower in ("private_key", "priv_key", "secret_key", "pk", "api_auth_token", "api_token", "auth_token"):
        return
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO bot_settings (user_id, key, value, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id, key) DO UPDATE SET
                value = excluded.value,
                updated_at = CURRENT_TIMESTAMP
        """, (uid, str(key), json.dumps(value)))
        conn.commit()
    except Exception as e:
        print(f"⚠️ Error saving setting: {e}", flush=True)
        raise
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def load_all_bot_settings(*, user_id: int) -> Dict[str, Any]:
    """Load settings strictly for the specified user_id. Unscoped/global reads are forbidden."""
    uid = _validate_user_id(user_id)
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT key, value FROM bot_settings WHERE user_id = ?", (uid,))
        rows = cursor.fetchall()
        settings = {}
        for row in rows:
            k = row["key"]
            if str(k).lower() in ("private_key", "priv_key", "secret_key", "pk", "api_auth_token", "api_token", "auth_token"):
                continue
            try:
                settings[k] = json.loads(row["value"])
            except Exception:
                settings[k] = row["value"]
        return settings
    except Exception as e:
        print(f"⚠️ Error loading bot settings: {e}", flush=True)
        return {}
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def get_bot_setting(key: str, default: Any = None, *, user_id: int) -> Any:
    """Retrieve a single setting strictly for user_id."""
    uid = _validate_user_id(user_id)
    settings = load_all_bot_settings(user_id=uid)
    return settings.get(key, default)


_CHAIN_CONTRACT_ENV_KEYS = {
    1: ("ETHEREUM_ARBITRAGE_CONTRACT", "ETH_ARBITRAGE_CONTRACT"),
    42161: ("ARBITRUM_ARBITRAGE_CONTRACT", "ARB_ARBITRAGE_CONTRACT"),
    8453: ("BASE_ARBITRAGE_CONTRACT",),
    137: ("POLYGON_ARBITRAGE_CONTRACT",),
    11155111: ("SEPOLIA_ARBITRAGE_CONTRACT",),
    84532: ("BASE_SEPOLIA_ARBITRAGE_CONTRACT",),
}


def resolve_user_contract_address(user_settings: Optional[Dict[str, Any]], chain_id: int) -> str:
    """Resolve DexArbitrage contract address for (user_settings, chain_id).

    Order:
    1. user_settings['contract_addresses'][str(chain_id)]
    2. user_settings['contract_address'] (when user has no map or chain matches active chain_id)
    3. Chain-specific environment variable / CHAIN_REGISTRY[chain_id]['arbitrage_contract']
    4. Global config.ARBITRAGE_CONTRACT_ADDRESS
    """
    cid = int(chain_id)
    if isinstance(user_settings, dict):
        cmap = user_settings.get("contract_addresses")
        if isinstance(cmap, dict):
            per_chain = str(cmap.get(str(cid)) or "").strip()
            if config.is_valid_ethereum_address(per_chain):
                return per_chain
        legacy_addr = str(user_settings.get("contract_address") or "").strip()
        if config.is_valid_ethereum_address(legacy_addr):
            try:
                user_cid = int(user_settings.get("chain_id", cid))
            except (TypeError, ValueError):
                user_cid = cid
            if not isinstance(cmap, dict) or not cmap or user_cid == cid:
                return legacy_addr

    for env_key in _CHAIN_CONTRACT_ENV_KEYS.get(cid, ()):
        env_val = str(os.getenv(env_key, "") or "").strip()
        if config.is_valid_ethereum_address(env_val):
            return env_val

    reg_addr = str(config.CHAIN_REGISTRY.get(cid, {}).get("arbitrage_contract") or "").strip()
    if config.is_valid_ethereum_address(reg_addr):
        return reg_addr

    global_addr = str(getattr(config, "ARBITRAGE_CONTRACT_ADDRESS", "") or "").strip()
    if config.is_valid_ethereum_address(global_addr):
        return global_addr
    return ""


def save_user_contract_address(chain_id: int, contract_address: str, *, user_id: int) -> Dict[str, str]:
    """Persist per-chain contract address for user_id without overwriting other chains."""
    uid = _validate_user_id(user_id)
    cid = int(chain_id)
    addr = str(contract_address or "").strip()
    settings = load_all_bot_settings(user_id=uid)
    raw_map = settings.get("contract_addresses")
    cmap: Dict[str, str] = dict(raw_map) if isinstance(raw_map, dict) else {}
    if addr:
        cmap[str(cid)] = addr
    else:
        cmap.pop(str(cid), None)
    save_bot_setting("contract_addresses", cmap, user_id=uid)
    try:
        active_cid = int(settings.get("chain_id", cid))
    except (TypeError, ValueError):
        active_cid = cid
    if active_cid == cid:
        save_bot_setting("contract_address", addr, user_id=uid)
    return cmap


def get_auto_trade_enabled_users() -> List[int]:
    """Return sorted list of active user_ids whose bot_settings explicitly opt into auto_trade."""
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT DISTINCT u.id
            FROM users u
            INNER JOIN bot_settings bs ON bs.user_id = u.id
            WHERE u.is_active = 1
              AND bs.key IN ('auto_trade', 'auto_trade_enabled')
              AND LOWER(TRIM(bs.value)) IN ('1', 'true', 'yes', 'on', '"1"', '"true"', '"yes"', '"on"')
            ORDER BY u.id ASC
        """)
        rows = cursor.fetchall()
        return [int(r["id"]) for r in rows if isinstance(r["id"], int) and r["id"] > 0]
    finally:
        conn.close()


# ============================================================
# TRADES MANAGEMENT (SCOPED TO user_id)
# ============================================================

def save_trade(trade_data: Dict[str, Any], *, user_id: int) -> int:
    """Save executed trade strictly attributed to user_id. Explicit user_id is mandatory."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()

    amount_in = float(trade_data.get("amount_in", 0.0))
    net_profit = float(trade_data.get("net_profit", trade_data.get("profit", 0.0)))
    roi = round((net_profit / amount_in * 100.0), 2) if amount_in > 0 else 0.0
    dex_fees = float(trade_data.get("dex_fees", amount_in * 0.006))
    initial_cap = float(trade_data.get("initial_capital", amount_in))
    tx_hash = trade_data.get("tx_hash", "")
    mode = trade_data.get("mode", "MOCK")
    chain_id = int(trade_data.get("chain_id", 1))

    cursor.execute("""
        INSERT INTO trades (
            user_id, tx_hash, chain_id, buy_dex, sell_dex, token_pair,
            amount_in, amount_out, gross_profit, net_profit,
            gas_used, gas_price_gwei, gas_cost_usdt, price_impact, slippage,
            status, mode, created_at, roi, initial_capital, dex_fees
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        uid,
        tx_hash,
        chain_id,
        trade_data.get("buy_dex") or trade_data.get("buy", "Uniswap_V2"),
        trade_data.get("sell_dex") or trade_data.get("sell", "SushiSwap_V2"),
        trade_data.get("token_pair") or trade_data.get("symbol", "WETH/USDT"),
        amount_in,
        float(trade_data.get("amount_out", 0.0)),
        float(trade_data.get("gross_profit", 0.0)),
        net_profit,
        int(trade_data.get("gas_used", 0)),
        float(trade_data.get("gas_price_gwei", 0.0)),
        float(trade_data.get("gas_cost_usdt", trade_data.get("fees", 0.0))),
        float(trade_data.get("price_impact", 0.0)),
        float(trade_data.get("slippage", 0.0)),
        trade_data.get("status", "CONFIRMED"),
        mode,
        trade_data.get("created_at") or utc_now_iso(),
        roi,
        initial_cap,
        dex_fees
    ))

    trade_id = cursor.lastrowid

    # Record all LIVE trades to the immutable risk_ledger attributed strictly to user_id
    if mode == "LIVE":
        try:
            cursor.execute("""
                INSERT INTO risk_ledger (
                    user_id, trade_id, tx_hash, chain_id, amount_in, net_profit, mode, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                uid,
                trade_id,
                tx_hash,
                chain_id,
                amount_in,
                net_profit,
                "LIVE",
                trade_data.get("status", "CONFIRMED"),
                trade_data.get("created_at") or utc_now_iso(),
            ))
        except Exception as e:
            print(f"⚠️ Error recording to risk ledger: {e}", flush=True)

    conn.commit()
    conn.close()

    # Record revenue allocation ONLY for confirmed LIVE trades with net profit > 0
    if mode == "LIVE" and trade_data.get("status") == "CONFIRMED" and net_profit > 0:
        token_sym = "USDT" if "USDT" in str(trade_data.get("token_pair", "")) else "USDC"
        record_treasury_allocation({
            "trade_id": trade_id,
            "tx_hash": tx_hash,
            "chain_id": chain_id,
            "token": token_sym,
            "gross_profit": float(trade_data.get("gross_profit", 0.0)),
            "net_profit": net_profit,
            "trading_capital": round(net_profit * 0.60, 4),
            "reserve": round(net_profit * 0.20, 4),
            "revenue": round(net_profit * 0.20, 4),
            "mode": "LIVE"
        }, user_id=uid)

    sync_trades_to_json_backup(user_id=uid)
    return trade_id


def get_all_trades(*, user_id: int, limit: int = 100, mode: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieve trades strictly for the specified user_id."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    if mode and mode != "ALL":
        cursor.execute("SELECT * FROM trades WHERE user_id = ? AND mode = ? ORDER BY id DESC LIMIT ?", (uid, mode, limit))
    else:
        cursor.execute("SELECT * FROM trades WHERE user_id = ? ORDER BY id DESC LIMIT ?", (uid, limit))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


get_trades = get_all_trades


def get_latest_trade(*, user_id: int, mode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Retrieve the latest trade strictly for user_id."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    if mode and mode != "ALL":
        cursor.execute("SELECT * FROM trades WHERE user_id = ? AND mode = ? ORDER BY id DESC LIMIT 1", (uid, mode))
    else:
        cursor.execute("SELECT * FROM trades WHERE user_id = ? ORDER BY id DESC LIMIT 1", (uid,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def get_total_trades(*, user_id: int, mode: Optional[str] = None) -> int:
    """Calculate total trade count strictly for user_id."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    if mode == "MOCK":
        cursor.execute("SELECT COUNT(*) FROM trades WHERE user_id = ? AND mode = 'MOCK' AND status IN ('CONFIRMED', 'SIMULATED')", (uid,))
    elif mode and mode != "ALL":
        cursor.execute("SELECT COUNT(*) FROM trades WHERE user_id = ? AND mode = ? AND status = 'CONFIRMED'", (uid, mode))
    elif mode == "ALL":
        cursor.execute("SELECT COUNT(*) FROM trades WHERE user_id = ? AND status IN ('CONFIRMED', 'SIMULATED')", (uid,))
    else:
        cursor.execute("SELECT COUNT(*) FROM trades WHERE user_id = ? AND mode = 'LIVE' AND status = 'CONFIRMED'", (uid,))
    count = cursor.fetchone()[0]
    conn.close()
    return count


def get_total_profit(*, user_id: int, mode: Optional[str] = None) -> float:
    """Calculate cumulative net profit strictly for user_id."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    if mode == "MOCK":
        cursor.execute("SELECT COALESCE(SUM(net_profit), 0.0) FROM trades WHERE user_id = ? AND mode = 'MOCK' AND status IN ('CONFIRMED', 'SIMULATED')", (uid,))
    elif mode and mode != "ALL":
        cursor.execute("SELECT COALESCE(SUM(net_profit), 0.0) FROM trades WHERE user_id = ? AND mode = ? AND status = 'CONFIRMED'", (uid, mode))
    elif mode == "ALL":
        cursor.execute("SELECT COALESCE(SUM(net_profit), 0.0) FROM trades WHERE user_id = ? AND status IN ('CONFIRMED', 'SIMULATED')", (uid,))
    else:
        cursor.execute("SELECT COALESCE(SUM(net_profit), 0.0) FROM trades WHERE user_id = ? AND mode = 'LIVE' AND status = 'CONFIRMED'", (uid,))
    total = cursor.fetchone()[0]
    conn.close()
    return round(float(total), 4)


def get_today_live_profit(*, user_id: int, mode: Optional[str] = "LIVE") -> float:
    """Return cumulative net profit/loss for today strictly for user_id.

    Phase 4 Invariants:
    1. Daily loss calculations use LIVE trades only (sourced from immutable risk_ledger).
    2. Sourced strictly for user_id so one user's loss never trips another user's breaker.
    3. Survives application restarts.
    """
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    if mode == "MOCK":
        cursor.execute("""
            SELECT COALESCE(SUM(net_profit), 0.0)
            FROM trades
            WHERE user_id = ? AND DATE(created_at) = DATE('now') AND mode = 'MOCK' AND status IN ('CONFIRMED','SIMULATED','REVERTED','UNPROFITABLE','FAILED')
        """, (uid,))
    else:
        cursor.execute("""
            SELECT COALESCE(SUM(net_profit), 0.0)
            FROM risk_ledger
            WHERE user_id = ? AND DATE(created_at) = DATE('now') AND mode = 'LIVE' AND status IN ('CONFIRMED','REVERTED','UNPROFITABLE','FAILED')
        """, (uid,))
    today_profit = cursor.fetchone()[0]
    conn.close()
    return round(float(today_profit), 4)


def delete_all_trades(*, user_id: int) -> int:
    """Delete trades, opportunity logs, and treasury records strictly for user_id.
    Never deletes other users' records.
    """
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM trades WHERE user_id = ?", (uid,))
    deleted = cursor.rowcount
    cursor.execute("DELETE FROM opportunity_log WHERE user_id = ?", (uid,))
    cursor.execute("DELETE FROM treasury_allocations WHERE user_id = ?", (uid,))
    cursor.execute("DELETE FROM treasury_withdrawals WHERE user_id = ?", (uid,))
    conn.commit()
    conn.close()

    user_backup = os.path.join(getattr(config, "DATA_DIR", "data"), "backups", f"user_{uid}_trades_backup.json")
    if os.path.exists(user_backup):
        try:
            with open(user_backup, "w", encoding="utf-8") as f:
                json.dump([], f)
        except Exception:
            pass
    return deleted


def get_live_pnl_summary(*, user_id: int, mode: Optional[str] = None) -> Dict[str, Any]:
    """Calculate PnL summary metrics strictly for user_id."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()

    if mode == "MOCK":
        where_clause = "WHERE user_id = ? AND mode = 'MOCK' AND status IN ('CONFIRMED', 'SIMULATED')"
        params = (uid,)
    elif mode and mode != "ALL":
        where_clause = "WHERE user_id = ? AND mode = ? AND status = 'CONFIRMED'"
        params = (uid, mode)
    elif mode == "ALL":
        where_clause = "WHERE user_id = ? AND status IN ('CONFIRMED', 'SIMULATED')"
        params = (uid,)
    else:
        where_clause = "WHERE user_id = ? AND mode = 'LIVE' AND status = 'CONFIRMED'"
        params = (uid,)

    cursor.execute(f"""
        SELECT
            COUNT(*) as total_trades,
            COALESCE(SUM(net_profit), 0.0) as total_net_profit,
            COALESCE(SUM(gross_profit), 0.0) as total_gross_profit,
            COALESCE(SUM(gas_cost_usdt), 0.0) as total_gas_spent,
            COALESCE(AVG(net_profit), 0.0) as avg_profit_per_trade,
            COALESCE(MAX(net_profit), 0.0) as max_profit_trade,
            COALESCE(SUM(CASE WHEN amount_in > 0 THEN amount_in ELSE initial_capital END), 0.0) as total_capital,
            COALESCE(SUM(CASE WHEN net_profit > 0 THEN 1 ELSE 0 END), 0) as winning_trades
        FROM trades
        {where_clause}
    """, params)
    row = dict(cursor.fetchone())

    recent_query = f"SELECT * FROM trades {where_clause} ORDER BY id DESC LIMIT 5"
    cursor.execute(recent_query, params)
    recent = [dict(r) for r in cursor.fetchall()]
    conn.close()

    total_tr = int(row.get("total_trades", 0))
    win_tr = int(row.get("winning_trades", 0))
    tot_net = float(row.get("total_net_profit", 0.0))
    tot_cap = float(row.get("total_capital", 0.0))

    win_rate = round((win_tr / total_tr * 100.0), 2) if total_tr > 0 else 0.0
    roi = round((tot_net / tot_cap * 100.0), 2) if tot_cap > 0 else 0.0

    row["recent_trades"] = recent
    row["total_net_profit"] = round(tot_net, 4)
    row["total_gross_profit"] = round(float(row.get("total_gross_profit", 0.0)), 4)
    row["total_gas_spent"] = round(float(row.get("total_gas_spent", 0.0)), 4)
    row["avg_profit_per_trade"] = round(float(row.get("avg_profit_per_trade", 0.0)), 4)
    row["win_rate"] = win_rate
    row["roi"] = roi
    row["winning_trades"] = win_tr
    row["treasury_buckets"] = get_treasury_buckets_summary(user_id=uid, mode=mode or "LIVE")
    return row


# ============================================================
# NON-CUSTODIAL PORTFOLIO (SCOPED TO user_id)
# ============================================================

def get_user_portfolio(*, user_id: int, chain_id: int) -> Optional[Dict[str, Any]]:
    """Retrieve non-custodial portfolio balances strictly for user_id on chain_id."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM portfolio WHERE user_id = ? AND chain_id = ?", (uid, chain_id))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def save_user_portfolio(*, user_id: int, data: Dict[str, Any]) -> None:
    """Save non-custodial portfolio balances strictly for user_id on chain_id."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO portfolio (
            user_id, wallet_address, chain_id, eth_balance, weth_balance,
            usdt_balance, usdc_balance, total_equity_usdt, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id, chain_id) DO UPDATE SET
            wallet_address = excluded.wallet_address,
            eth_balance = excluded.eth_balance,
            weth_balance = excluded.weth_balance,
            usdt_balance = excluded.usdt_balance,
            usdc_balance = excluded.usdc_balance,
            total_equity_usdt = excluded.total_equity_usdt,
            updated_at = CURRENT_TIMESTAMP
    """, (
        uid,
        data.get("wallet_address", ""),
        int(data.get("chain_id", 8453)),
        float(data.get("eth_balance", 0.0)),
        float(data.get("weth_balance", 0.0)),
        float(data.get("usdt_balance", 0.0)),
        float(data.get("usdc_balance", 0.0)),
        float(data.get("total_equity_usdt", 0.0))
    ))
    conn.commit()
    conn.close()


# ============================================================
# BACKUP & RESTORE (SCOPED PER USER)
# ============================================================

def sync_trades_to_json_backup(*, user_id: int):
    """Sync user-specific trades into partitioned user backup JSON."""
    uid = _validate_user_id(user_id)
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM trades WHERE user_id = ? ORDER BY id ASC", (uid,))
        rows = cursor.fetchall()

        trades_list = [dict(row) for row in rows]
        user_backup_dir = os.path.join(getattr(config, "DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")), "backups")
        os.makedirs(user_backup_dir, exist_ok=True)
        user_backup_file = os.path.join(user_backup_dir, f"user_{uid}_trades_backup.json")
        with open(user_backup_file, "w", encoding="utf-8") as f:
            json.dump(trades_list, f, indent=2)
    except Exception as e:
        print(f"⚠️ JSON backup sync error: {e}", flush=True)
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def restore_trades_from_json_backup(json_path: str, *, target_user_id: Optional[int] = None) -> int:
    """Restore trades from JSON backup strictly to the reserved legacy owner.

    Legacy historical records must only be restored to the reserved legacy owner.
    Active registered users are strictly forbidden from receiving legacy backup records.
    If target_user_id is supplied, it must match the resolved legacy owner ID;
    supplying an active user ID raises ValueError.
    """
    if not os.path.exists(json_path):
        return 0
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    restored_count = 0
    try:
        from migrations import resolve_or_create_legacy_owner
        legacy_owner_id = resolve_or_create_legacy_owner(conn)

        if target_user_id is not None:
            validated_id = _validate_user_id(target_user_id)
            if validated_id != legacy_owner_id:
                raise ValueError(
                    f"Legacy historical records can only be restored to the reserved legacy owner (id={legacy_owner_id}). "
                    f"Active user_id={validated_id} cannot receive legacy backup records."
                )

        target_user_id = legacy_owner_id

        with open(json_path, "r", encoding="utf-8") as f:
            backup = json.load(f)
        if backup and isinstance(backup, list):
            for t in backup:
                cursor.execute("""
                    INSERT INTO trades (
                        user_id, tx_hash, chain_id, buy_dex, sell_dex, token_pair,
                        amount_in, amount_out, gross_profit, net_profit,
                        gas_used, gas_price_gwei, gas_cost_usdt, price_impact, slippage,
                        status, mode, created_at, roi, initial_capital, dex_fees
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    target_user_id,
                    t.get("tx_hash", "0xbackup"),
                    int(t.get("chain_id", 1)),
                    t.get("buy_dex", "Uniswap_V2"),
                    t.get("sell_dex", "SushiSwap_V2"),
                    t.get("token_pair", "WETH/USDT"),
                    float(t.get("amount_in", 0.0)),
                    float(t.get("amount_out", 0.0)),
                    float(t.get("gross_profit", 0.0)),
                    float(t.get("net_profit", 0.0)),
                    int(t.get("gas_used", 0)),
                    float(t.get("gas_price_gwei", 0.0)),
                    float(t.get("gas_cost_usdt", 0.0)),
                    float(t.get("price_impact", 0.0)),
                    float(t.get("slippage", 0.0)),
                    t.get("status", "CONFIRMED"),
                    t.get("mode", "MOCK"),
                    t.get("created_at") or utc_now_iso(),
                    float(t.get("roi", 0.0)),
                    float(t.get("initial_capital", 0.0)),
                    float(t.get("dex_fees", 0.0))
                ))
                restored_count += 1
            conn.commit()
    except Exception as e:
        print(f"⚠️ Restore trades backup error: {e}", flush=True)
        raise
    finally:
        conn.close()
    return restored_count


# ============================================================
# TREASURY & PROFIT WITHDRAWALS (SCOPED TO user_id)
# ============================================================

def record_treasury_withdrawal(data: Dict[str, Any], *, user_id: int) -> int:
    """Record a profit withdrawal strictly attributed to user_id."""
    uid = _validate_user_id(user_id)
    status = str(data.get("status", "CONFIRMED")).upper().strip()
    tx_hash = str(data.get("tx_hash", "")).strip()
    mode = str(data.get("mode", "LIVE")).upper().strip()
    raw_amount = data.get("amount", 0.0)
    try:
        amount = abs(float(raw_amount))
    except (TypeError, ValueError):
        raise ValueError(f"Invalid withdrawal amount: {raw_amount}")

    if amount <= 0.0:
        raise ValueError("Withdrawal amount must be greater than 0.")

    if status == "CONFIRMED":
        if mode == "LIVE":
            if not tx_hash or tx_hash.startswith("0xtreasury_") or len(tx_hash) != 66 or not tx_hash.startswith("0x"):
                raise ValueError(
                    f"Cannot record withdrawal as CONFIRMED without a verified 66-character EVM transaction hash (got: '{tx_hash}')"
                )

    create_database()
    conn = get_connection()
    cursor = conn.cursor()

    # Idempotency check: prevent duplicate records for the same transaction hash per user
    if tx_hash:
        cursor.execute("SELECT id, status, amount FROM treasury_withdrawals WHERE user_id = ? AND tx_hash = ?", (uid, tx_hash))
        existing = cursor.fetchone()
        if existing:
            wid = existing["id"]
            if existing["status"] == "CONFIRMED":
                conn.close()
                return wid
            if status == "CONFIRMED":
                cursor.execute("""
                    UPDATE treasury_withdrawals
                    SET status = 'CONFIRMED', notes = ?, amount = ?
                    WHERE id = ? AND user_id = ?
                """, (data.get("notes", ""), amount, wid, uid))
                conn.commit()
                conn.close()
                return wid

    cursor.execute("""
        INSERT INTO treasury_withdrawals (
            user_id, tx_hash, chain_id, token, amount, recipient_address, status, mode, notes, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        uid,
        tx_hash,
        int(data.get("chain_id", 11155111)),
        data.get("token", "USDT"),
        amount,
        data.get("recipient_address", ""),
        status,
        mode,
        data.get("notes", ""),
        data.get("created_at") or utc_now_iso()
    ))
    wid = cursor.lastrowid
    conn.commit()
    conn.close()
    return wid


def get_treasury_withdrawal_by_tx(tx_hash: str, *, user_id: int) -> Optional[Dict[str, Any]]:
    """Retrieve existing withdrawal record strictly for user_id by transaction hash."""
    uid = _validate_user_id(user_id)
    if not tx_hash:
        return None
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM treasury_withdrawals WHERE user_id = ? AND tx_hash = ? ORDER BY id DESC LIMIT 1", (uid, tx_hash))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def get_total_withdrawn(*, user_id: int, mode: Optional[str] = None, token: Optional[str] = None) -> float:
    """Calculate total profit withdrawn to date strictly for user_id."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    params = [uid]
    if mode == "MOCK":
        query = "SELECT COALESCE(SUM(amount), 0.0) FROM treasury_withdrawals WHERE user_id = ? AND mode = 'MOCK' AND status IN ('CONFIRMED', 'SIMULATED')"
    elif mode and mode != "ALL":
        query = "SELECT COALESCE(SUM(amount), 0.0) FROM treasury_withdrawals WHERE user_id = ? AND mode = ? AND status = 'CONFIRMED'"
        params.append(mode)
    elif mode == "ALL":
        query = "SELECT COALESCE(SUM(amount), 0.0) FROM treasury_withdrawals WHERE user_id = ? AND (status = 'CONFIRMED' OR (mode = 'MOCK' AND status = 'SIMULATED'))"
    else:
        query = "SELECT COALESCE(SUM(amount), 0.0) FROM treasury_withdrawals WHERE user_id = ? AND mode = 'LIVE' AND status = 'CONFIRMED'"

    if token:
        query += " AND token = ?"
        params.append(token)

    cursor.execute(query, tuple(params))
    total = cursor.fetchone()[0]
    conn.close()
    return round(float(total), 4)


def get_treasury_withdrawals(*, user_id: int, limit: int = 50, mode: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieve history of profit withdrawals strictly for user_id."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    if mode and mode != "ALL":
        cursor.execute("SELECT * FROM treasury_withdrawals WHERE user_id = ? AND mode = ? ORDER BY id DESC LIMIT ?", (uid, mode, limit))
    else:
        cursor.execute("SELECT * FROM treasury_withdrawals WHERE user_id = ? ORDER BY id DESC LIMIT ?", (uid, limit))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_withdrawable_profit(*, user_id: int, mode: Optional[str] = "LIVE") -> float:
    """Calculate available realized profit ready for withdrawal strictly for user_id."""
    uid = _validate_user_id(user_id)
    target_mode = mode if mode else "LIVE"
    total_profit = get_total_profit(user_id=uid, mode=target_mode)
    total_withdrawn = get_total_withdrawn(user_id=uid, mode=target_mode)
    return round(max(0.0, total_profit - total_withdrawn), 4)


def record_treasury_allocation(data: Dict[str, Any], *, user_id: int) -> int:
    """Record a multi-bucket revenue distribution event strictly attributed to user_id."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO treasury_allocations (
            user_id, trade_id, tx_hash, chain_id, token, gross_profit, net_profit,
            trading_capital, reserve, revenue, mode, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        uid,
        data.get("trade_id", 0),
        data.get("tx_hash", ""),
        int(data.get("chain_id", 11155111)),
        data.get("token", "USDT"),
        float(data.get("gross_profit", 0.0)),
        float(data.get("net_profit", 0.0)),
        float(data.get("trading_capital", 0.0)),
        float(data.get("reserve", 0.0)),
        float(data.get("revenue", 0.0)),
        data.get("mode", "LIVE"),
        data.get("created_at") or utc_now_iso()
    ))
    alloc_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return alloc_id


def get_treasury_allocations(*, user_id: int, limit: int = 50, mode: Optional[str] = "LIVE") -> List[Dict[str, Any]]:
    """Retrieve history of revenue distributions strictly for user_id."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    if mode and mode != "ALL":
        cursor.execute("SELECT * FROM treasury_allocations WHERE user_id = ? AND mode = ? ORDER BY id DESC LIMIT ?", (uid, mode, limit))
    else:
        cursor.execute("SELECT * FROM treasury_allocations WHERE user_id = ? ORDER BY id DESC LIMIT ?", (uid, limit))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_treasury_buckets_summary(*, user_id: int, token: Optional[str] = None, mode: Optional[str] = "LIVE") -> Dict[str, Any]:
    """Retrieve cumulative breakdown across Trading Capital, Reserve, and Revenue strictly for user_id."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    conditions = ["user_id = ?"]
    params = [uid]
    if mode and mode != "ALL":
        conditions.append("mode = ?")
        params.append(mode)
    if token:
        conditions.append("token = ?")
        params.append(token)
    where_sql = " WHERE " + " AND ".join(conditions)
    query = f"""
        SELECT
            COALESCE(SUM(trading_capital), 0.0) as total_trading_capital,
            COALESCE(SUM(reserve), 0.0) as total_reserve,
            COALESCE(SUM(revenue), 0.0) as total_revenue,
            COALESCE(SUM(net_profit), 0.0) as total_allocated
        FROM treasury_allocations
        {where_sql}
    """
    cursor.execute(query, tuple(params))
    row = dict(cursor.fetchone())
    conn.close()
    return {
        "trading_capital": round(float(row["total_trading_capital"]), 4),
        "reserve": round(float(row["total_reserve"]), 4),
        "revenue": round(float(row["total_revenue"]), 4),
        "total_allocated": round(float(row["total_allocated"]), 4),
    }


# ============================================================
# MULTI-USER AUTHENTICATION, SESSIONS & RATE LIMITING
# ============================================================

def _validate_rate_limit_params(max_attempts: Any, window_seconds: Any, lockout_seconds: Any):
    """Enforce strictly positive integer parameters for rate limits."""
    for name, val in [("max_attempts", max_attempts), ("window_seconds", window_seconds), ("lockout_seconds", lockout_seconds)]:
        if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            raise ValueError(f"{name} must be a strictly positive integer, got: {repr(val)}")


def reserve_login_attempt(
    ip_hash: str, user_hash: str,
    ip_max: int = 20, pair_max: int = 5,
    window_seconds: int = 900, pending_ttl_seconds: int = 30
) -> Tuple[bool, Optional[str], Optional[int]]:
    """Atomically reserve a unique login attempt slot.

    Returns:
        (allowed: bool, reservation_id: Optional[str], retry_after_seconds: Optional[int])
    """
    create_database()
    _validate_rate_limit_params(ip_max, window_seconds, pending_ttl_seconds)
    _validate_rate_limit_params(pair_max, window_seconds, pending_ttl_seconds)

    reservation_id = secrets.token_hex(16)
    conn = get_connection()
    cursor = conn.cursor()
    conn.execute("BEGIN IMMEDIATE TRANSACTION")
    try:
        # Active attempts definition: FAILED attempts in window OR unexpired PENDING reservations
        # 1. Count active attempts for this IP in the window
        cursor.execute("""
            SELECT COUNT(*) FROM login_attempt_reservations
            WHERE ip_hash = ?
              AND (
                  (status = 'FAILED' AND created_at > datetime('now', '-' || ? || ' seconds'))
                  OR (status = 'PENDING' AND expires_at > CURRENT_TIMESTAMP)
              )
        """, (ip_hash, window_seconds))
        ip_active_count = cursor.fetchone()[0]

        if ip_active_count >= ip_max:
            conn.commit()
            return False, None, window_seconds

        # 2. Count active attempts for this (IP, User) pair in the window
        cursor.execute("""
            SELECT COUNT(*) FROM login_attempt_reservations
            WHERE ip_hash = ? AND user_hash = ?
              AND (
                  (status = 'FAILED' AND created_at > datetime('now', '-' || ? || ' seconds'))
                  OR (status = 'PENDING' AND expires_at > CURRENT_TIMESTAMP)
              )
        """, (ip_hash, user_hash, window_seconds))
        pair_active_count = cursor.fetchone()[0]

        if pair_active_count >= pair_max:
            conn.commit()
            return False, None, window_seconds

        # 3. Insert unique PENDING reservation
        cursor.execute("""
            INSERT INTO login_attempt_reservations (
                reservation_id, ip_hash, user_hash, status, expires_at
            ) VALUES (?, ?, ?, 'PENDING', datetime('now', '+' || ? || ' seconds'))
        """, (reservation_id, ip_hash, user_hash, pending_ttl_seconds))

        conn.commit()
        return True, reservation_id, None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def confirm_login_failure(reservation_id: str) -> None:
    """Mark this specific reservation as FAILED. Touches no other record."""
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE login_attempt_reservations
        SET status = 'FAILED'
        WHERE reservation_id = ? AND status = 'PENDING'
    """, (reservation_id,))
    conn.commit()
    conn.close()


def release_login_reservation(reservation_id: str) -> None:
    """Release this specific reservation on successful login.

    Leaves all concurrent failed and pending reservations of other requests untouched!
    """
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE login_attempt_reservations
        SET status = 'RELEASED'
        WHERE reservation_id = ? AND status = 'PENDING'
    """, (reservation_id,))
    conn.commit()
    conn.close()


def check_and_record_registration_attempt_atomic(
    ip_hash: str, max_allowed: int = 3, window_seconds: int = 3600, lockout_seconds: int = 3600
) -> Tuple[bool, Optional[int]]:
    """Atomically consume registration attempt: attempts 1..max_allowed succeed; subsequent attempts blocked."""
    create_database()
    _validate_rate_limit_params(max_allowed, window_seconds, lockout_seconds)

    conn = get_connection()
    cursor = conn.cursor()
    conn.execute("BEGIN IMMEDIATE TRANSACTION")
    try:
        cursor.execute("""
            SELECT attempt_count, strftime('%s', first_attempt_at), strftime('%s', blocked_until), strftime('%s', 'now')
            FROM registration_rate_limits
            WHERE ip_hash = ?
        """, (ip_hash,))
        row = cursor.fetchone()

        now_ts = int(conn.execute("SELECT strftime('%s', 'now')").fetchone()[0])
        if row:
            attempts, first_ts, blocked_ts, _ = row
            attempts = int(attempts)
            first_ts = int(first_ts) if first_ts else 0
            blocked_ts = int(blocked_ts) if blocked_ts else 0

            # 1. Currently active lockout
            if blocked_ts and now_ts < blocked_ts:
                conn.commit()
                return False, (blocked_ts - now_ts)

            # 2. Lockout expired or window expired: reset to attempt 1 (allowed)
            if (blocked_ts and now_ts >= blocked_ts) or (now_ts - first_ts > window_seconds):
                cursor.execute("""
                    UPDATE registration_rate_limits
                    SET attempt_count = 1,
                        first_attempt_at = CURRENT_TIMESTAMP,
                        last_attempt_at = CURRENT_TIMESTAMP,
                        blocked_until = NULL
                    WHERE ip_hash = ?
                """, (ip_hash,))
                conn.commit()
                return True, None

            # 3. Within window: check if threshold already reached
            if attempts >= max_allowed:
                cursor.execute("""
                    UPDATE registration_rate_limits
                    SET blocked_until = datetime('now', '+' || ? || ' seconds'),
                        last_attempt_at = CURRENT_TIMESTAMP
                    WHERE ip_hash = ?
                """, (lockout_seconds, ip_hash))
                conn.commit()
                return False, lockout_seconds

            # Still within allowed attempts (e.g. attempt 2 or 3)
            new_attempts = attempts + 1
            cursor.execute("""
                UPDATE registration_rate_limits
                SET attempt_count = ?,
                    last_attempt_at = CURRENT_TIMESTAMP
                WHERE ip_hash = ?
            """, (new_attempts, ip_hash))
            conn.commit()
            return True, None
        else:
            # First attempt: record count 1 and allow
            cursor.execute("""
                INSERT INTO registration_rate_limits (ip_hash, attempt_count, first_attempt_at, last_attempt_at, blocked_until)
                VALUES (?, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, NULL)
            """, (ip_hash,))
            conn.commit()
            return True, None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def register_user_atomic(username: str, email: Optional[str], password_hash: str) -> Dict[str, Any]:
    """Atomically provision new user identity with safe non-custodial defaults."""
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    conn.execute("BEGIN IMMEDIATE TRANSACTION")
    try:
        norm_user = username.strip()
        norm_email = email.strip().lower() if email and email.strip() else None

        cursor.execute("""
            INSERT INTO users (username, email, password_hash, role, is_active)
            VALUES (?, ?, ?, 'USER', 1)
        """, (norm_user, norm_email, password_hash))
        new_uid = cursor.lastrowid

        # Provision safe non-custodial user defaults strictly scoped to new_uid
        default_cid = int(getattr(config, "CHAIN_ID", 8453))
        if default_cid not in config.CHAIN_REGISTRY:
            default_cid = 8453
        default_sym = str(config.CHAIN_REGISTRY.get(default_cid, {}).get("default_symbol") or getattr(config, "SYMBOL", "WETH/USDT"))
        cursor.execute("INSERT INTO bot_settings (user_id, key, value) VALUES (?, 'trading_mode', 'MOCK')", (new_uid,))
        cursor.execute("INSERT INTO bot_settings (user_id, key, value) VALUES (?, 'auto_trade', 'false')", (new_uid,))
        cursor.execute("INSERT INTO bot_settings (user_id, key, value) VALUES (?, 'live_trading_armed', 'false')", (new_uid,))
        cursor.execute("INSERT INTO bot_settings (user_id, key, value) VALUES (?, 'emergency_stop', 'true')", (new_uid,))
        cursor.execute("INSERT INTO bot_settings (user_id, key, value) VALUES (?, 'chain_id', ?)", (new_uid, str(default_cid)))
        cursor.execute("INSERT INTO bot_settings (user_id, key, value) VALUES (?, 'symbol', ?)", (new_uid, json.dumps(default_sym)))

        conn.commit()
        return {"id": new_uid, "username": norm_user, "email": norm_email, "role": "USER"}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_user_by_username_or_email(norm_identifier: str) -> Optional[Dict[str, Any]]:
    """Lookup user by case-insensitive username or email."""
    create_database()
    clean = norm_identifier.strip().lower()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, username, email, password_hash, role, is_active, created_at
        FROM users
        WHERE LOWER(username) = ? OR LOWER(email) = ?
        LIMIT 1
    """, (clean, clean))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def get_user_by_id(user_id: int) -> Optional[Dict[str, Any]]:
    """Lookup user by explicit positive integer ID."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, username, email, role, is_active, created_at
        FROM users
        WHERE id = ?
        LIMIT 1
    """, (uid,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def create_user_session(user_id: int, client_ip: str, user_agent: Optional[str] = None) -> str:
    """Generate 256-bit opaque token and store SHA-256 hash in SQLite."""
    uid = _validate_user_id(user_id)
    create_database()
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    ip_hash = hashlib.sha256(client_ip.encode("utf-8")).hexdigest()

    conn = get_connection()
    cursor = conn.cursor()
    conn.execute("BEGIN IMMEDIATE TRANSACTION")
    try:
        # Absolute lifetime: 12 hours (43200 seconds)
        cursor.execute("""
            INSERT INTO user_sessions (user_id, session_token_hash, ip_hash, user_agent, expires_at)
            VALUES (?, ?, ?, ?, datetime('now', '+43200 seconds'))
        """, (uid, token_hash, ip_hash, user_agent or ""))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return raw_token


def get_session_by_token_hash(token_hash: str) -> Optional[Dict[str, Any]]:
    """Retrieve active session record by SHA-256 hash."""
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT s.id, s.user_id, s.session_token_hash, s.ip_hash, s.user_agent,
               strftime('%s', s.created_at) as created_ts,
               strftime('%s', s.last_activity) as last_act_ts,
               strftime('%s', s.expires_at) as exp_ts,
               strftime('%s', 'now') as now_ts,
               u.username, u.email, u.role, u.is_active
        FROM user_sessions s
        JOIN users u ON s.user_id = u.id
        WHERE s.session_token_hash = ?
    """, (token_hash,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def slide_session_activity(session_id: int) -> None:
    """Update last_activity timestamp for an active session."""
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE user_sessions SET last_activity = CURRENT_TIMESTAMP WHERE id = ?", (session_id,))
    conn.commit()
    conn.close()


def revoke_session_by_hash(token_hash: str) -> None:
    """Revoke only the specified session record (single device logout)."""
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM user_sessions WHERE session_token_hash = ?", (token_hash,))
    conn.commit()
    conn.close()


def revoke_all_user_sessions(user_id: int) -> int:
    """Revoke all sessions for user_id (global multi-device logout)."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM user_sessions WHERE user_id = ?", (uid,))
    count = cursor.rowcount
    conn.commit()
    conn.close()
    return count


def rotate_session_atomic(
    old_token_hash: str, authenticating_user_id: int, new_token_hash: str, ip_hash: str, user_agent: Optional[str] = None
) -> None:
    """Atomically rotate session with strict ownership validation."""
    uid = _validate_user_id(authenticating_user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    conn.execute("BEGIN IMMEDIATE TRANSACTION")
    try:
        # 1. Verify existence, validity, and strict ownership
        cursor.execute("""
            SELECT id, user_id, strftime('%s', expires_at), strftime('%s', 'now')
            FROM user_sessions
            WHERE session_token_hash = ?
        """, (old_token_hash,))
        row = cursor.fetchone()

        if not row:
            conn.rollback()
            raise PermissionError("Cannot rotate non-existent or revoked session.")

        sess_id, owner_uid, exp_ts, now_ts = row
        if owner_uid != uid:
            conn.rollback()
            raise PermissionError("Cross-user session rotation strictly forbidden.")

        if int(now_ts) >= int(exp_ts):
            cursor.execute("DELETE FROM user_sessions WHERE id = ?", (sess_id,))
            conn.commit()
            raise PermissionError("Cannot rotate expired session.")

        # 2. Delete old session and assert exactly 1 row deleted
        cursor.execute("DELETE FROM user_sessions WHERE session_token_hash = ? AND user_id = ?", (old_token_hash, uid))
        if cursor.rowcount != 1:
            conn.rollback()
            raise RuntimeError("Session rotation race condition: old session could not be atomically revoked.")

        # 3. Insert new session
        cursor.execute("""
            INSERT INTO user_sessions (user_id, session_token_hash, ip_hash, user_agent, expires_at)
            VALUES (?, ?, ?, ?, datetime('now', '+43200 seconds'))
        """, (uid, new_token_hash, ip_hash, user_agent or ""))

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def cleanup_expired_sessions() -> int:
    """Delete expired or idle sessions (> 2h idle or > 12h absolute)."""
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        DELETE FROM user_sessions
        WHERE expires_at <= CURRENT_TIMESTAMP
           OR (strftime('%s', 'now') - strftime('%s', last_activity)) > 7200
    """)
    removed = cursor.rowcount
    conn.commit()
    conn.close()
    return removed


def _api_key_hmac_secret() -> bytes:
    """Return HMAC secret derived from config.SECRET_KEY."""
    secret = getattr(config, "SECRET_KEY", None) or "dev-fallback-secret"
    if isinstance(secret, bytes):
        return secret
    return str(secret).encode("utf-8")


def _hash_api_key(raw_key: str) -> str:
    """Compute HMAC-SHA256 digest of a platform API key."""
    return hmac.new(_api_key_hmac_secret(), raw_key.encode("utf-8"), hashlib.sha256).hexdigest()


def _normalize_api_scopes(scopes: Optional[str]) -> str:
    """Validate and normalize comma-separated API key scopes."""
    if scopes is None or not str(scopes).strip():
        return "read,trade"
    tokens = [s.strip().lower() for s in str(scopes).split(",") if s.strip()]
    allowed = {"read", "trade"}
    if not tokens or any(tok not in allowed for tok in tokens):
        raise ValueError("Invalid scopes; allowed values are 'read' and 'trade'.")
    if "trade" in tokens:
        return "read,trade"
    return "read"


def issue_user_api_key(user_id: int, label: str = "Default API Key", scopes: str = "read,trade") -> Dict[str, Any]:
    """Generate and persist a new platform API key for an active user (returns plaintext key once)."""
    uid = _validate_user_id(user_id)
    clean_label = str(label or "Default API Key").strip()[:80] or "Default API Key"
    norm_scopes = _normalize_api_scopes(scopes)

    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id, is_active, username FROM users WHERE id = ?", (uid,))
        user_row = cursor.fetchone()
        if not user_row or not user_row["is_active"]:
            raise ValueError(f"Active user id={uid} not found.")

        raw_key = f"dex_{secrets.token_urlsafe(32)}"
        key_prefix = raw_key[:12]
        key_hash = _hash_api_key(raw_key)
        created_at = utc_now_iso()

        cursor.execute("""
            INSERT INTO user_api_keys (user_id, label, key_prefix, key_hash, scopes, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (uid, clean_label, key_prefix, key_hash, norm_scopes, created_at))
        key_id = cursor.lastrowid
        conn.commit()
        return {
            "id": key_id,
            "user_id": uid,
            "label": clean_label,
            "key_prefix": key_prefix,
            "scopes": norm_scopes,
            "created_at": created_at,
            "last_used_at": None,
            "revoked_at": None,
            "api_key": raw_key,
        }
    finally:
        conn.close()


def list_user_api_keys(user_id: int) -> List[Dict[str, Any]]:
    """List metadata for all API keys owned by user_id without exposing hashes or raw keys."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT id, user_id, label, key_prefix, scopes, created_at, last_used_at, revoked_at
            FROM user_api_keys
            WHERE user_id = ?
            ORDER BY id DESC
        """, (uid,))
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def revoke_user_api_key(user_id: int, key_id: int) -> bool:
    """Revoke an API key owned by user_id."""
    uid = _validate_user_id(user_id)
    create_database()
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            UPDATE user_api_keys
            SET revoked_at = ?
            WHERE id = ? AND user_id = ? AND revoked_at IS NULL
        """, (utc_now_iso(), int(key_id), uid))
        revoked = cursor.rowcount > 0
        conn.commit()
        return revoked
    finally:
        conn.close()


def authenticate_api_key(raw_key: str) -> Optional[Dict[str, Any]]:
    """Authenticate a platform-issued API key and return associated user/scope info if active."""
    if not raw_key or not isinstance(raw_key, str):
        return None
    token = raw_key.strip()
    if not token.startswith("dex_") or len(token) < 20:
        return None

    create_database()
    key_hash = _hash_api_key(token)
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT
                k.id AS key_id,
                k.user_id AS user_id,
                k.label AS label,
                k.key_prefix AS key_prefix,
                k.scopes AS scopes,
                k.revoked_at AS revoked_at,
                u.username AS username,
                u.email AS email,
                u.role AS role,
                u.is_active AS is_active
            FROM user_api_keys k
            INNER JOIN users u ON u.id = k.user_id
            WHERE k.key_hash = ?
            LIMIT 1
        """, (key_hash,))
        row = cursor.fetchone()
        if not row:
            return None
        if row["revoked_at"] is not None or not row["is_active"]:
            return None
        username_lower = str(row["username"] or "").lower()
        if username_lower in ("legacy_internal_owner", "system_legacy_owner"):
            return None

        cursor.execute(
            "UPDATE user_api_keys SET last_used_at = ? WHERE id = ?",
            (utc_now_iso(), row["key_id"]),
        )
        conn.commit()

        scopes_list = [s.strip().lower() for s in str(row["scopes"] or "read").split(",") if s.strip()]
        return {
            "key_id": row["key_id"],
            "user_id": row["user_id"],
            "username": row["username"],
            "email": row["email"],
            "role": row["role"],
            "label": row["label"],
            "key_prefix": row["key_prefix"],
            "scopes": scopes_list,
        }
    finally:
        conn.close()


# ============================================================
# 24/7 MAX SPREAD LOGS (86,400 ROLLING 1-SECOND SNAPSHOTS IN IST)
# ============================================================

MAX_SPREAD_LOGS_24H = 86400
SPREAD_LOG_MAX_PER_DAY = 86400
SPREAD_LOG_RETENTION_DAYS = 5
_SPREAD_LOGS_MAX_AGE_SEC = 86400


def _get_ist_tz():
    from datetime import timedelta
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Asia/Kolkata")
    except Exception:
        return timezone(timedelta(hours=5, minutes=30))


def format_ist_timestamp(epoch_sec: Optional[float] = None) -> str:
    """Format epoch seconds (or current UTC instant) in Indian Standard Time: YYYY-MM-DD HH:MM:SS IST."""
    import time as _time
    ts = float(epoch_sec if epoch_sec is not None else _time.time())
    dt_ist = datetime.fromtimestamp(ts, tz=_get_ist_tz())
    return dt_ist.strftime("%Y-%m-%d %H:%M:%S IST")


def ensure_spread_logs_table(conn: Optional[sqlite3.Connection] = None) -> None:
    """Idempotently ensure the persistent 24/7 max-spread logs table (IST schema) and indexes exist."""
    db_key = ""
    if conn is None:
        db_key = _resolve_db_path_key(getattr(config, "DATABASE_NAME", DATABASE_NAME))
    else:
        try:
            db_list = conn.execute("PRAGMA database_list").fetchall()
            if db_list and db_list[0]["file"]:
                db_key = _resolve_db_path_key(str(db_list[0]["file"]))
        except Exception:
            db_key = ""
    if db_key and db_key in _SPREAD_LOGS_SCHEMA_VERIFIED_PATHS:
        return

    own_conn = conn is None
    c = get_connection() if own_conn else conn
    try:
        cur = c.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS spread_logs_24h (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_ist TEXT NOT NULL,
                ist_date TEXT NOT NULL DEFAULT '',
                epoch_sec INTEGER NOT NULL,
                pair TEXT NOT NULL,
                buy_dex TEXT NOT NULL,
                sell_dex TEXT NOT NULL,
                buy_price REAL NOT NULL,
                sell_price REAL NOT NULL,
                max_spread_pct REAL NOT NULL,
                required_spread_pct REAL NOT NULL,
                est_net_usdt REAL NOT NULL
            )
        """)
        cols = {str(r["name"]) for r in cur.execute("PRAGMA table_info(spread_logs_24h)").fetchall()}
        if "timestamp_ist" not in cols or "epoch_sec" not in cols or "timestamp_utc" in cols:
            cur.execute("DROP TABLE IF EXISTS spread_logs_24h_new")
            cur.execute("""
                CREATE TABLE spread_logs_24h_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp_ist TEXT NOT NULL,
                    ist_date TEXT NOT NULL DEFAULT '',
                    epoch_sec INTEGER NOT NULL,
                    pair TEXT NOT NULL,
                    buy_dex TEXT NOT NULL,
                    sell_dex TEXT NOT NULL,
                    buy_price REAL NOT NULL,
                    sell_price REAL NOT NULL,
                    max_spread_pct REAL NOT NULL,
                    required_spread_pct REAL NOT NULL,
                    est_net_usdt REAL NOT NULL
                )
            """)
            old_rows = cur.execute("SELECT * FROM spread_logs_24h ORDER BY id ASC").fetchall()
            for r in old_rows:
                rd = dict(r)
                ep = int(rd.get("epoch_sec") or int(float(rd.get("created_at_epoch") or 0)))
                ts_ist = str(rd.get("timestamp_ist") or format_ist_timestamp(ep if ep > 0 else None))
                ist_d = str(rd.get("ist_date") or (ts_ist[:10] if len(ts_ist) >= 10 else format_ist_date(ep if ep > 0 else None)))
                cur.execute(
                    """
                    INSERT INTO spread_logs_24h_new (
                        timestamp_ist, ist_date, epoch_sec, pair, buy_dex, sell_dex,
                        buy_price, sell_price, max_spread_pct, required_spread_pct, est_net_usdt
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ts_ist,
                        ist_d,
                        ep,
                        str(rd.get("pair") or ""),
                        str(rd.get("buy_dex") or ""),
                        str(rd.get("sell_dex") or ""),
                        float(rd.get("buy_price") or 0.0),
                        float(rd.get("sell_price") or 0.0),
                        float(rd.get("max_spread_pct") or 0.0),
                        float(rd.get("required_spread_pct") or 0.0),
                        float(rd.get("est_net_usdt") or 0.0),
                    ),
                )
            cur.execute("DROP TABLE spread_logs_24h")
            cur.execute("ALTER TABLE spread_logs_24h_new RENAME TO spread_logs_24h")
        elif "ist_date" not in cols:
            cur.execute("ALTER TABLE spread_logs_24h ADD COLUMN ist_date TEXT NOT NULL DEFAULT ''")

        cur.execute(
            """
            UPDATE spread_logs_24h
            SET ist_date = substr(timestamp_ist, 1, 10)
            WHERE (ist_date = '' OR ist_date IS NULL) AND length(timestamp_ist) >= 10
            """
        )

        cur.execute("CREATE INDEX IF NOT EXISTS idx_spread_logs_24h_epoch_sec ON spread_logs_24h(epoch_sec)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_spread_logs_24h_pair_id ON spread_logs_24h(pair, id DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_spread_logs_24h_ts_ist ON spread_logs_24h(timestamp_ist)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_spread_logs_24h_ist_date_id ON spread_logs_24h(ist_date, id DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_spread_logs_24h_ist_date_spread ON spread_logs_24h(ist_date, max_spread_pct DESC, id DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_spread_logs_24h_ist_date_pair_id ON spread_logs_24h(ist_date, pair, id DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_spread_logs_24h_ist_date_net ON spread_logs_24h(ist_date, est_net_usdt, id DESC)")
        if own_conn:
            c.commit()
        if db_key:
            with _DB_INIT_LOCK:
                _SPREAD_LOGS_SCHEMA_VERIFIED_PATHS.add(db_key)
    finally:
        if own_conn:
            c.close()


def format_ist_date(epoch_sec: Optional[float] = None) -> str:
    """Return current or epoch date string in IST: YYYY-MM-DD."""
    import time as _time
    ts = float(epoch_sec if epoch_sec is not None else _time.time())
    return datetime.fromtimestamp(ts, tz=_get_ist_tz()).strftime("%Y-%m-%d")


def _extract_ist_date(ts_ist: str, epoch_sec: Optional[float] = None) -> str:
    s = str(ts_ist or "").strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return format_ist_date(epoch_sec)


def get_retained_ist_cutoff_date(
    retention_days: int = SPREAD_LOG_RETENTION_DAYS,
    reference_epoch: Optional[float] = None,
) -> str:
    """Return oldest retained IST YYYY-MM-DD date keeping today + (retention_days - 1) prior IST days."""
    import time as _time
    from datetime import timedelta

    ts = float(reference_epoch if reference_epoch is not None else _time.time())
    days_keep = max(1, int(retention_days or SPREAD_LOG_RETENTION_DAYS))
    today_dt = datetime.fromtimestamp(ts, tz=_get_ist_tz()).date()
    return (today_dt - timedelta(days=days_keep - 1)).strftime("%Y-%m-%d")


def _cleanup_expired_spread_csv_files(cutoff_date: str, logs_dir: Optional[str] = None) -> int:
    """Remove expired daily spread_logs_YYYY-MM-DD.csv files older than cutoff_date."""
    import re
    import config as _cfg

    target_dir = str(logs_dir or getattr(_cfg, "SPREAD_LOGS_DIR", "") or "").strip()
    if not target_dir:
        base_dir = str(getattr(_cfg, "BASE_DIR", os.path.dirname(os.path.abspath(__file__))))
        target_dir = os.path.join(base_dir, "logs")
    if not os.path.isdir(target_dir):
        return 0
    removed = 0
    pat = re.compile(r"^spread_logs_(\d{4}-\d{2}-\d{2})\.csv$")
    try:
        for fname in os.listdir(target_dir):
            m = pat.match(fname)
            if m and m.group(1) < cutoff_date:
                try:
                    os.remove(os.path.join(target_dir, fname))
                    removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return removed


def cleanup_expired_spread_logs(
    retention_days: int = SPREAD_LOG_RETENTION_DAYS,
    *,
    conn: Optional[sqlite3.Connection] = None,
    reference_epoch: Optional[float] = None,
    logs_dir: Optional[str] = None,
) -> int:
    """Purge spread logs and daily CSV archives older than the most recent N IST calendar days."""
    cutoff_date = get_retained_ist_cutoff_date(retention_days=retention_days, reference_epoch=reference_epoch)
    own_conn = conn is None
    c = get_connection() if own_conn else conn
    deleted = 0
    try:
        ensure_spread_logs_table(c)
        cur = c.cursor()
        cur.execute(
            """
            DELETE FROM spread_logs_24h
            WHERE (ist_date != '' AND ist_date < ?)
               OR (ist_date = '' AND substr(timestamp_ist, 1, 10) < ?)
            """,
            (cutoff_date, cutoff_date),
        )
        deleted = int(cur.rowcount or 0)
        if own_conn:
            c.commit()
    finally:
        if own_conn:
            c.close()
    _cleanup_expired_spread_csv_files(cutoff_date, logs_dir=logs_dir)
    return deleted


def record_spread_log_24h(
    entry: Dict[str, Any],
    *,
    max_rows: Optional[int] = None,
    max_age_sec: Optional[int] = None,
    retention_days: Optional[int] = None,
) -> int:
    """Persist one 1-second max-spread pair snapshot in SQLite with 86,400/day cap and 5-day IST auto-cleanup."""
    import time as _time

    now_ep = int(entry.get("epoch_sec") if entry.get("epoch_sec") is not None else float(entry.get("created_at_epoch") or _time.time()))
    ts_ist = str(entry.get("timestamp_ist") or format_ist_timestamp(now_ep))
    row_ist_date = str(entry.get("ist_date") or _extract_ist_date(ts_ist, now_ep))
    day_cap = max(1, int(max_rows if max_rows is not None else SPREAD_LOG_MAX_PER_DAY))
    keep_days = max(1, int(retention_days if retention_days is not None else SPREAD_LOG_RETENTION_DAYS))

    conn = get_connection()
    try:
        ensure_spread_logs_table(conn)
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO spread_logs_24h (
                timestamp_ist, ist_date, epoch_sec, pair, buy_dex, sell_dex,
                buy_price, sell_price, max_spread_pct, required_spread_pct, est_net_usdt
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts_ist,
                row_ist_date,
                now_ep,
                str(entry.get("pair") or ""),
                str(entry.get("buy_dex") or ""),
                str(entry.get("sell_dex") or ""),
                float(entry.get("buy_price") or 0.0),
                float(entry.get("sell_price") or 0.0),
                float(entry.get("max_spread_pct") or 0.0),
                float(entry.get("required_spread_pct") or 0.0),
                float(entry.get("est_net_usdt") or 0.0),
            ),
        )
        new_id = int(cur.lastrowid or 0)

        # Enforce strict cap of max_rows (86,400) per IST calendar day
        cur.execute("SELECT COUNT(*) FROM spread_logs_24h WHERE ist_date = ?", (row_ist_date,))
        day_total = int((cur.fetchone() or [0])[0] or 0)
        if day_total > day_cap:
            cur.execute(
                """
                DELETE FROM spread_logs_24h
                WHERE ist_date = ? AND id NOT IN (
                    SELECT id FROM spread_logs_24h
                    WHERE ist_date = ?
                    ORDER BY id DESC
                    LIMIT ?
                )
                """,
                (row_ist_date, row_ist_date, day_cap),
            )

        # Auto-purge logs older than the most recent 5 IST calendar days (keep today + 4 prior IST days)
        cleanup_expired_spread_logs(retention_days=keep_days, conn=conn)
        conn.commit()
        return new_id
    finally:
        conn.close()


def get_spread_log_days_summary(
    retention_days: int = SPREAD_LOG_RETENTION_DAYS,
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> List[Dict[str, Any]]:
    """Return available retained IST dates (up to N days) with log count, cap (86,400), peak spread %, and peak pair."""
    keep_days = max(1, int(retention_days or SPREAD_LOG_RETENTION_DAYS))
    today_ist = format_ist_date()
    cutoff_date = get_retained_ist_cutoff_date(retention_days=keep_days)
    own_conn = conn is None
    c = get_connection() if own_conn else conn
    try:
        ensure_spread_logs_table(c)
        cur = c.cursor()
        cur.execute(
            """
            SELECT ist_date,
                   COUNT(*) AS total_logs,
                   MAX(CASE WHEN UPPER(COALESCE(pair, '')) != 'WARMING_UP' THEN max_spread_pct ELSE NULL END) AS peak_spread_pct,
                   SUM(CASE WHEN UPPER(COALESCE(pair, '')) != 'WARMING_UP' AND est_net_usdt > 0 THEN 1 ELSE 0 END) AS positive_count,
                   MAX(CASE WHEN UPPER(COALESCE(pair, '')) != 'WARMING_UP' AND est_net_usdt > 0 THEN est_net_usdt ELSE 0 END) AS best_positive_net_usdt
            FROM spread_logs_24h
            WHERE ist_date != '' AND ist_date >= ?
            GROUP BY ist_date
            ORDER BY ist_date DESC
            LIMIT ?
            """,
            (cutoff_date, keep_days),
        )
        buckets = cur.fetchall()
        out: List[Dict[str, Any]] = []
        for b in buckets:
            d_str = str(b["ist_date"])
            cur.execute(
                """
                SELECT pair, max_spread_pct, required_spread_pct
                FROM spread_logs_24h
                WHERE ist_date = ? AND UPPER(COALESCE(pair, '')) != 'WARMING_UP'
                ORDER BY est_net_usdt DESC, max_spread_pct DESC, id DESC
                LIMIT 1
                """,
                (d_str,),
            )
            pr = cur.fetchone()
            pos_cnt = int(b["positive_count"] or 0)
            best_pos = round(float(b["best_positive_net_usdt"] or 0.0), 4) if pos_cnt > 0 else 0.0
            peak_spread = round(float(pr["max_spread_pct"] or 0.0), 4) if pr and pr["max_spread_pct"] is not None else 0.0
            peak_req = round(float(pr["required_spread_pct"] or 0.0), 4) if pr and pr["required_spread_pct"] is not None else 0.0
            out.append({
                "ist_date": d_str,
                "is_today": (d_str == today_ist),
                "total_logs": int(b["total_logs"] or 0),
                "max_logs": SPREAD_LOG_MAX_PER_DAY,
                "peak_spread_pct": peak_spread,
                "peak_pair": str(pr["pair"]) if pr else "--",
                "peak_required_spread_pct": peak_req,
                "positive_count": pos_cnt,
                "best_positive_net_usdt": best_pos,
            })
        return out
    finally:
        if own_conn:
            c.close()


def get_spread_logs_24h(
    limit: int = 200,
    offset: int = 0,
    pair: str = "ALL",
    peaks_only: bool = False,
    ist_date: Optional[str] = None,
    positive_only: bool = False,
    min_net: Optional[float] = None,
) -> Dict[str, Any]:
    """Return paginated retained IST max-spread logs, today's count, 5-day buckets, and peak summary."""
    lim = max(1, min(500, int(limit or 200)))
    off = max(0, int(offset or 0))
    pair_norm = str(pair or "ALL").strip()
    filter_pair = bool(pair_norm and pair_norm.upper() != "ALL")
    date_norm = str(ist_date or "").strip()
    filter_date = bool(date_norm and date_norm.lower() != "all")
    today_ist = format_ist_date()

    conn = get_connection()
    try:
        ensure_spread_logs_table(conn)
        cur = conn.cursor()

        cur.execute("SELECT COUNT(*) FROM spread_logs_24h")
        total_count = int((cur.fetchone() or [0])[0] or 0)

        cur.execute("SELECT COUNT(*) FROM spread_logs_24h WHERE ist_date = ?", (today_ist,))
        today_count = int((cur.fetchone() or [0])[0] or 0)

        peak_clauses = ["UPPER(COALESCE(pair, '')) != 'WARMING_UP'"]
        peak_params: List[Any] = []
        if filter_date:
            peak_clauses.append("ist_date = ?")
            peak_params.append(date_norm)
        if filter_pair:
            peak_clauses.append("pair = ?")
            peak_params.append(pair_norm)
        peak_where = f"WHERE {' AND '.join(peak_clauses)}"
        cur.execute(
            f"""
            SELECT id, pair, max_spread_pct, required_spread_pct, est_net_usdt, buy_dex, sell_dex, timestamp_ist
            FROM spread_logs_24h
            {peak_where}
            ORDER BY est_net_usdt DESC, max_spread_pct DESC, id DESC
            LIMIT 1
            """,
            tuple(peak_params),
        )
        peak_row = cur.fetchone()
        peak_id = int(peak_row["id"]) if peak_row else -1

        pos_scope_clauses = list(peak_clauses) + ["est_net_usdt > 0"]
        pos_scope_where = f"WHERE {' AND '.join(pos_scope_clauses)}"
        cur.execute(
            f"""
            SELECT COUNT(*) AS cnt, COALESCE(MAX(est_net_usdt), 0.0) AS max_net
            FROM spread_logs_24h
            {pos_scope_where}
            """,
            tuple(peak_params),
        )
        pos_agg = cur.fetchone()
        positive_count = int(pos_agg["cnt"] or 0) if pos_agg else 0
        best_positive_net = round(float(pos_agg["max_net"] or 0.0), 4) if positive_count > 0 else 0.0

        where_clauses = []
        where_params: List[Any] = []
        if filter_date:
            where_clauses.append("ist_date = ?")
            where_params.append(date_norm)
        if filter_pair:
            where_clauses.append("pair = ?")
            where_params.append(pair_norm)
        if positive_only and (min_net is None or float(min_net) <= 0.0):
            where_clauses.append("est_net_usdt > 0")
        elif min_net is not None:
            min_v = float(min_net)
            if min_v <= 0.0:
                where_clauses.append("est_net_usdt > ?")
            else:
                where_clauses.append("est_net_usdt >= ?")
            where_params.append(min_v)

        if peaks_only:
            peak_scope_clauses = ["UPPER(COALESCE(pair, '')) != 'WARMING_UP'"] + where_clauses
            peak_scope_sql = f"WHERE {' AND '.join(peak_scope_clauses)}"
            peaks_cte = f"""
                WITH scoped AS (
                    SELECT id, timestamp_ist, ist_date, epoch_sec, pair, buy_dex, sell_dex,
                           buy_price, sell_price, max_spread_pct, required_spread_pct, est_net_usdt,
                           ROW_NUMBER() OVER (
                               PARTITION BY CAST((epoch_sec + 19800) / 3600 AS INTEGER)
                               ORDER BY est_net_usdt DESC, max_spread_pct DESC, id DESC
                           ) AS hr_rn
                    FROM spread_logs_24h
                    {peak_scope_sql}
                ),
                peaks AS (
                    SELECT id, timestamp_ist, ist_date, epoch_sec, pair, buy_dex, sell_dex,
                           buy_price, sell_price, max_spread_pct, required_spread_pct, est_net_usdt
                    FROM scoped
                    WHERE hr_rn = 1
                       OR (required_spread_pct > 0 AND max_spread_pct >= required_spread_pct)
                       OR est_net_usdt > 0
                       OR id = ?
                )
            """
            cte_params = tuple(where_params) + (peak_id,)
            cur.execute(f"{peaks_cte} SELECT COUNT(*) FROM peaks", cte_params)
            filtered_count = int((cur.fetchone() or [0])[0] or 0)
            cur.execute(
                f"""
                {peaks_cte}
                SELECT id, timestamp_ist, ist_date, epoch_sec, pair, buy_dex, sell_dex,
                       buy_price, sell_price, max_spread_pct, required_spread_pct, est_net_usdt
                FROM peaks
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                cte_params + (lim, off),
            )
        else:
            where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
            if where_clauses:
                cur.execute(f"SELECT COUNT(*) FROM spread_logs_24h {where_sql}", tuple(where_params))
                filtered_count = int((cur.fetchone() or [0])[0] or 0)
            else:
                filtered_count = total_count

            cur.execute(
                f"""
                SELECT id, timestamp_ist, ist_date, epoch_sec, pair, buy_dex, sell_dex,
                       buy_price, sell_price, max_spread_pct, required_spread_pct, est_net_usdt
                FROM spread_logs_24h
                {where_sql}
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                tuple(where_params) + (lim, off),
            )

        rows = [
            {
                "id": int(r["id"]),
                "timestamp_ist": str(r["timestamp_ist"]),
                "ist_date": str(r["ist_date"] or _extract_ist_date(str(r["timestamp_ist"]), int(r["epoch_sec"]))),
                "epoch_sec": int(r["epoch_sec"]),
                "pair": str(r["pair"]),
                "buy_dex": str(r["buy_dex"]),
                "sell_dex": str(r["sell_dex"]),
                "buy_price": float(r["buy_price"]),
                "sell_price": float(r["sell_price"]),
                "max_spread_pct": float(r["max_spread_pct"]),
                "required_spread_pct": float(r["required_spread_pct"]),
                "est_net_usdt": float(r["est_net_usdt"]),
            }
            for r in cur.fetchall()
        ]
        daily_buckets = get_spread_log_days_summary(retention_days=SPREAD_LOG_RETENTION_DAYS, conn=conn)

        return {
            "logs": rows,
            "total_count": total_count,
            "today_count": today_count,
            "today_ist_date": today_ist,
            "ist_date": date_norm if filter_date else "ALL",
            "retention_days": SPREAD_LOG_RETENTION_DAYS,
            "daily_buckets": daily_buckets,
            "filtered_count": filtered_count,
            "peaks_only": bool(peaks_only),
            "positive_only": bool(positive_only or (min_net is not None and float(min_net) >= 0.0)),
            "min_net": float(min_net) if min_net is not None else None,
            "positive_count": positive_count,
            "best_positive_net_usdt": best_positive_net,
            "max_rows": MAX_SPREAD_LOGS_24H,
            "limit": lim,
            "offset": off,
            "pair": pair_norm if filter_pair else "ALL",
            "peak_spread_pct": round(float(peak_row["max_spread_pct"]), 4) if peak_row else 0.0,
            "peak_net_usdt": round(float(peak_row["est_net_usdt"]), 4) if peak_row else 0.0,
            "peak_pair": str(peak_row["pair"]) if peak_row else "--",
            "peak_buy_dex": str(peak_row["buy_dex"]) if peak_row else "",
            "peak_sell_dex": str(peak_row["sell_dex"]) if peak_row else "",
            "peak_required_spread_pct": round(float(peak_row["required_spread_pct"]), 4) if peak_row else 0.0,
            "peak_est_net_usdt": round(float(peak_row["est_net_usdt"]), 4) if peak_row else 0.0,
            "peak_timestamp_ist": str(peak_row["timestamp_ist"]) if peak_row else "",
        }
    finally:
        conn.close()


def query_spread_logs_for_export(
    date_ist: Optional[str] = None,
    pair: str = "ALL",
    positive_only: bool = False,
    peaks_only: bool = False,
    min_net: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Query retained spread log records ordered chronologically for CSV export (optional YYYY-MM-DD filter)."""
    pair_norm = str(pair or "ALL").strip()
    filter_pair = bool(pair_norm and pair_norm.upper() != "ALL")
    date_norm = str(date_ist or "").strip()
    filter_date = bool(date_norm and date_norm.lower() != "all")

    clauses = []
    params: List[Any] = []
    if filter_date:
        clauses.append("(ist_date = ? OR timestamp_ist LIKE ?)")
        params.extend([date_norm, f"{date_norm} %"])
    if filter_pair:
        clauses.append("pair = ?")
        params.append(pair_norm)
    if peaks_only:
        clauses.append("((required_spread_pct > 0 AND max_spread_pct >= required_spread_pct) OR est_net_usdt > 0)")
    if positive_only and (min_net is None or float(min_net) <= 0.0):
        clauses.append("est_net_usdt > 0")
    elif min_net is not None:
        min_v = float(min_net)
        clauses.append("est_net_usdt > ?" if min_v <= 0.0 else "est_net_usdt >= ?")
        params.append(min_v)

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = (
        "SELECT id, timestamp_ist, ist_date, epoch_sec, pair, buy_dex, sell_dex, "
        "buy_price, sell_price, max_spread_pct, required_spread_pct, est_net_usdt "
        f"FROM spread_logs_24h {where_sql} ORDER BY id ASC"
    )

    conn = get_connection()
    try:
        ensure_spread_logs_table(conn)
        cur = conn.cursor()
        cur.execute(sql, tuple(params))
        raw_rows = cur.fetchall()
        rows: List[Dict[str, Any]] = [
            {
                "id": int(r["id"]),
                "timestamp_ist": str(r["timestamp_ist"]),
                "ist_date": str(r["ist_date"] or _extract_ist_date(str(r["timestamp_ist"]), int(r["epoch_sec"]))),
                "epoch_sec": int(r["epoch_sec"]),
                "pair": str(r["pair"]),
                "buy_dex": str(r["buy_dex"]),
                "sell_dex": str(r["sell_dex"]),
                "buy_price": float(r["buy_price"]),
                "sell_price": float(r["sell_price"]),
                "max_spread_pct": float(r["max_spread_pct"]),
                "required_spread_pct": float(r["required_spread_pct"]),
                "est_net_usdt": float(r["est_net_usdt"]),
            }
            for r in raw_rows
        ]
        top_peak_id: Optional[int] = None
        top_peak_tuple = (0.0, -1)
        for row in rows:
            sp_val = float(row["max_spread_pct"] or 0.0)
            row_id = int(row["id"] or 0)
            if sp_val > 0.0 and (sp_val, row_id) > top_peak_tuple:
                top_peak_tuple = (sp_val, row_id)
                top_peak_id = row_id

        for row in rows:
            ts_ist = str(row["timestamp_ist"] or "").strip()
            parts = ts_ist.split(" ", 1)
            time_part = parts[1].strip() if len(parts) == 2 and parts[1].strip() else (ts_ist or "--:--:-- IST")
            req_val = float(row["required_spread_pct"] or 0.0)
            sp_val = float(row["max_spread_pct"] or 0.0)
            net_val = float(row["est_net_usdt"] or 0.0)
            if top_peak_id is not None and row["id"] == top_peak_id:
                row["peak_status"] = f"TOP_PEAK ({time_part})"
            elif (req_val > 0.0 and sp_val >= req_val) or net_val > 0.0:
                row["peak_status"] = "PEAK"
            else:
                row["peak_status"] = "NORMAL"
        return rows
    finally:
        conn.close()

