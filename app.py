"""100% Decentralized Crypto Arbitrage Web Application.

Connects the user interface to decentralized exchanges (Uniswap V2, SushiSwap V2)
via Web3 JSON-RPC. Completely eliminates all centralized exchange code, APIs,
and credentials. Supports MOCK, TESTNET, and LIVE trading modes.
"""
import csv
import functools
import hashlib
import hmac
import io
import math
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Any, Optional, List, Tuple

def load_and_sanitize_dotenv(dotenv_path: Optional[str] = None):
    """Load .env file and sanitize empty variables with inline comments.

    Ensures that empty variables with inline comments (e.g. 'PRIVATE_KEY= # comment')
    load as truly empty strings (''), while real values with inline comments
    (e.g. 'RPC_URL=https://... # comment') work properly.
    """
    if dotenv_path is None:
        dotenv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")

    # 1. Standard python-dotenv load
    try:
        from dotenv import load_dotenv
        load_dotenv(dotenv_path=dotenv_path)
    except ImportError:
        pass

    # 2. Direct pure-Python parsing & sanitization directly from .env file
    if os.path.isfile(dotenv_path):
        try:
            with open(dotenv_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip()

                    # Check if empty variable with inline comment: e.g. VAR= # comment
                    if v.startswith("#"):
                        v = ""
                    else:
                        if not ((v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'"))):
                            if " #" in v:
                                v = v.split(" #", 1)[0].strip()
                            elif "\t#" in v:
                                v = v.split("\t#", 1)[0].strip()
                        if (v.startswith('"') and v.endswith('"') and len(v) >= 2) or (v.startswith("'") and v.endswith("'") and len(v) >= 2):
                            v = v[1:-1]
                    v = v.strip()
                    os.environ[k] = v
        except Exception:
            pass

    # 3. Final sweep to catch any variable whose value begins with '#'
    for k, v in list(os.environ.items()):
        if isinstance(v, str) and v.strip().startswith("#"):
            os.environ[k] = ""


load_and_sanitize_dotenv()

from flask import Flask, Response, jsonify, render_template, request, g

from auth import (
    authenticate_user,
    hash_password,
    validate_password_nist,
    validate_username,
    get_client_ip,
    validate_strict_origin,
    generate_pre_auth_csrf,
    verify_pre_auth_csrf,
    generate_post_auth_csrf,
    verify_post_auth_csrf,
    create_session_for_user,
    validate_session_token,
    rotate_session,
    revoke_current_session,
    revoke_all_sessions,
    require_user_auth,
)

import config
from arbitrage import (
    analyze_market,
    calculate_dynamic_trade_amount,
    compute_required_net_profit_usdt,
    daily_loss_limit_reached,
    emergency_stop_active,
    execute_real_trade,
    is_effective_emergency_stop,
    resolve_quote_pool_liquidity_usd,
)
from dex_engine import (
    get_block_number,
    get_gas_price,
    simulate_atomic_arbitrage,
)
from dex_contract import DEX_ARBITRAGE_ABI
from live_verification import get_live_verification_status, run_live_verification
from market_stream import public_bbo_stream
from wallet_manager import get_wallet_balances
from trader_lock import acquire_auto_trader_lock, release_auto_trader_lock
import database
from database import (
    create_database,
    get_all_trades,
    get_latest_trade,
    get_total_profit,
    get_total_trades,
    load_all_bot_settings,
    save_bot_setting,
    save_trade,
    get_live_pnl_summary,
    delete_all_trades,
    record_treasury_withdrawal,
    get_treasury_withdrawal_by_tx,
    get_total_withdrawn,
    get_treasury_withdrawals,
    get_withdrawable_profit,
    get_treasury_buckets_summary,
    get_treasury_allocations,
    get_auto_trade_enabled_users,
    resolve_user_contract_address,
    save_user_contract_address,
    issue_user_api_key,
    list_user_api_keys,
    revoke_user_api_key,
    utc_now_iso,
    utc_now_ms,
)
from notifier import get_email_config, send_trade_email_async, send_trade_email_sync

app = Flask(__name__)
app.secret_key = getattr(config, "SECRET_KEY", None)
app.config.update(
    SESSION_COOKIE_NAME=getattr(config, "SESSION_COOKIE_NAME", "session_id"),
    SESSION_COOKIE_HTTPONLY=getattr(config, "SESSION_COOKIE_HTTPONLY", True),
    SESSION_COOKIE_SAMESITE=getattr(config, "SESSION_COOKIE_SAMESITE", "Lax"),
    SESSION_COOKIE_SECURE=getattr(config, "SESSION_COOKIE_SECURE", False),
)
SERVER_STARTED_AT = time.time()

def get_cors_allowed_origins() -> set:
    """Return configured set of allowed CORS origins.

    Configured via CORS_ALLOWED_ORIGINS environment variable (comma-separated).
    Defaults to local development and current host origins.
    Never allows wildcard origins with credentials.
    """
    allowed = set()
    env_origins = os.environ.get("CORS_ALLOWED_ORIGINS", "").strip()
    if env_origins:
        for orig in env_origins.split(","):
            orig_clean = orig.strip().rstrip("/")
            if orig_clean:
                allowed.add(orig_clean)

    # Local development origins
    allowed.update({
        "http://localhost:5000",
        "http://127.0.0.1:5000",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    })

    # Host-matching origin for current server
    try:
        host = request.host
        if host:
            allowed.add(f"http://{host}")
            allowed.add(f"https://{host}")
    except Exception:
        pass

    return allowed


def is_cors_origin_allowed(origin: str) -> bool:
    """Check if request origin is in explicitly allowed origins."""
    if not origin:
        return False
    clean_origin = origin.strip().rstrip("/")
    allowed = get_cors_allowed_origins()
    return clean_origin in allowed


@app.before_request
def handle_cors_preflight():
    """Handle CORS preflight OPTIONS requests before routing."""
    if request.method == "OPTIONS" and request.path.startswith("/api/"):
        origin = request.headers.get("Origin")
        if origin:
            if not is_cors_origin_allowed(origin):
                return jsonify({
                    "success": False,
                    "message": "Forbidden: CORS origin not allowed."
                }), 403
            clean_origin = origin.strip().rstrip("/")
            resp = jsonify({"success": True})
            resp.headers["Access-Control-Allow-Origin"] = clean_origin
            resp.headers["Access-Control-Allow-Credentials"] = "true"
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = (
                "Authorization, Content-Type, X-API-Token, X-API-Key, X-Auth-Token, "
                "X-CSRF-Token, X-Requested-With, Accept, Origin"
            )
            resp.headers["Access-Control-Max-Age"] = "86400"
            resp.headers["Vary"] = "Origin"
            return resp, 200
        return jsonify({"success": True}), 200


@app.after_request
def add_cors_and_security_headers(response):
    """Add defensive CORS and security headers for /api/ endpoints."""
    if request.path.startswith("/api/"):
        origin = request.headers.get("Origin")
        if origin and is_cors_origin_allowed(origin):
            clean_origin = origin.strip().rstrip("/")
            response.headers["Access-Control-Allow-Origin"] = clean_origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = (
                "Authorization, Content-Type, X-API-Token, X-API-Key, X-Auth-Token, "
                "X-CSRF-Token, X-Requested-With, Accept, Origin"
            )
            response.headers["Access-Control-Max-Age"] = "86400"
            response.headers["Vary"] = "Origin"
        elif origin:
            # Explicit Origin sent but not allowed: do not set Access-Control-Allow-Origin
            response.headers["Vary"] = "Origin"

    return response

# Ensure database tables exist
create_database()
print(f"[DEX App] Database initialized: {config.DATABASE_NAME}", flush=True)

# Start background on-chain DEX stream
if getattr(config, "ON_CHAIN_STREAM_ENABLED", True):
    public_bbo_stream.start()

# Auto-scrub any legacy plaintext private keys from SQLite
try:
    from database import scrub_legacy_private_keys
    scrub_legacy_private_keys()
except Exception:
    pass

# Startup inspection: validate DEX routers across all registered chains
try:
    config.validate_all_chain_configurations()
except Exception as _r_err:
    print(f"[DEX App] Router configuration check warning: {_r_err}", flush=True)

def _has_persisted_armed_live_user() -> bool:
    """Return True if any user explicitly persisted live_trading_armed=true in SQLite without emergency_stop."""
    try:
        import database as _db_boot
        with _db_boot.get_connection() as conn:
            armed_rows = conn.execute(
                "SELECT DISTINCT user_id FROM bot_settings WHERE key = 'live_trading_armed' AND LOWER(value) IN ('true', '1', '\"true\"')"
            ).fetchall()
            for row in armed_rows:
                uid_val = row[0]
                u_settings = load_all_bot_settings(user_id=uid_val) or {}
                if bool(u_settings.get("live_trading_armed", False)) and not bool(u_settings.get("emergency_stop", True)):
                    return True
    except Exception:
        pass
    return False


# Phase 4 Mandatory Runtime Safety Controls:
# Global defaults remain fail-closed unless explicitly persisted by a user without Emergency Stop.
config.AUTO_TRADE_ENABLED = False
config.LIVE_TRADING_ARMED = bool(getattr(config, "LIVE_TRADING_ARMED", False) or _has_persisted_armed_live_user())
config.EMERGENCY_STOP = True
config.TRADING_MODE = "MOCK"


# =====================================================
# BACKGROUND AUTO TRADER & USER-ISOLATED AUDIT LOG
# =====================================================

# Rolling in-memory execution diagnostics & status scoped strictly per user_id
user_execution_audit_logs: Dict[int, list] = {}
user_last_trade_results: Dict[int, Optional[Dict[str, Any]]] = {}
user_execution_statuses: Dict[int, str] = {}
user_auto_trader_details: Dict[int, Dict[str, Any]] = {}
MAX_AUDIT_LOGS = 50
PENDING_SIGNATURE_LOG_COOLDOWN_SEC = 60.0
_pending_signature_log_cache: Dict[Tuple[int, int, str, str, str], float] = {}


def _resolve_active_quote_token(pair_str: Optional[str], fallback: str = "USD") -> str:
    """Return the quote currency symbol (e.g. 'USDC', 'USDT') for a pair string, falling back to 'USD' if unknown."""
    s = str(pair_str or "").strip()
    if "/" in s:
        quote = s.split("/", 1)[1].strip()
        if quote:
            return quote
    return fallback


def _invalidate_market_and_spread_caches(user_id: Optional[int] = None) -> None:
    """Clear cached market/spread quotes and stale status telemetry after config changes."""
    try:
        import arbitrage as _arb_cache_mod
        _arb_cache_mod._MARKET_CACHE.clear()
    except Exception:
        pass
    try:
        with _LIVE_SPREADS_CACHE_LOCK:
            _LIVE_SPREADS_CACHE.clear()
    except Exception:
        pass
    if user_id is not None:
        existing_det = user_auto_trader_details.get(user_id)
        if isinstance(existing_det, dict) and existing_det.get("status_code") != "EXECUTING":
            user_auto_trader_details.pop(user_id, None)


def _set_auto_trader_status(
    user_id: int,
    exec_status: str,
    status_code: str,
    reason: str = "",
    *,
    effective_trade_amount: Optional[float] = None,
    wallet_stable_balance: Optional[float] = None,
    wallet_eth_balance: Optional[float] = None,
    min_profit_threshold: Optional[float] = None,
    best_net_profit_usdt: Optional[float] = None,
) -> None:
    """Update both human-readable execution status and structured auto-trader telemetry for user_id."""
    user_execution_statuses[user_id] = exec_status
    user_auto_trader_details[user_id] = {
        "status_code": str(status_code or "STANDBY"),
        "reason": str(reason or ""),
        "execution_status": str(exec_status or "STANDBY"),
        "effective_trade_amount": float(effective_trade_amount) if effective_trade_amount is not None else None,
        "wallet_stable_balance": float(wallet_stable_balance) if wallet_stable_balance is not None else None,
        "wallet_eth_balance": float(wallet_eth_balance) if wallet_eth_balance is not None else None,
        "min_profit_threshold": float(min_profit_threshold) if min_profit_threshold is not None else None,
        "best_net_profit_usdt": float(best_net_profit_usdt) if best_net_profit_usdt is not None else None,
        "stale_balance": bool(status_code == "RPC_RETRY"),
        "updated_at": utc_now_iso(),
    }


def _derive_auto_status_code(exec_status: str, last_res: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    txt = str(exec_status or "STANDBY").strip()
    upper = txt.upper()
    if "EMERGENCY STOP" in upper:
        return "EMERGENCY_STOP_ACTIVE", txt
    if "DAILY LOSS" in upper:
        return "DAILY_LOSS_LIMIT", txt
    if "INSUFFICIENT" in upper:
        return "INSUFFICIENT_WALLET_BALANCE", txt
    if "BELOW MIN PROFIT" in upper or "UNPROFITABLE SPREAD" in upper or "INSUFFICIENT_PROFIT" in upper:
        return "BELOW_MIN_PROFIT_THRESHOLD", txt
    if "EXECUTING" in upper:
        return "EXECUTING", txt
    if "ATOMIC TRADE FILLED" in upper:
        return "FILLED", txt
    if "PENDING_SIGNATURE" in upper or "METAMASK SIGNING REQUIRED" in upper:
        return "PENDING_SIGNATURE", txt
    if "NOT ARMED" in upper:
        return "NOT_ARMED", txt
    if "CONNECT WALLET" in upper:
        return "INSUFFICIENT_WALLET_BALANCE", txt
    if "NO PROFITABLE SPREAD" in upper:
        return "NO_PROFITABLE_SPREAD", txt
    if "QUOTE_ONLY" in upper:
        return "QUOTE_ONLY", txt
    if "AUTO TRADE DISABLED" in upper:
        return "STANDBY", "Auto-Trade disabled"
    if isinstance(last_res, dict) and last_res.get("skip_reason"):
        sr = str(last_res.get("skip_reason") or "")
        if "INSUFFICIENT" in sr.upper():
            return "INSUFFICIENT_WALLET_BALANCE", sr
        if "INSUFFICIENT_PROFIT" in sr.upper() or "MIN_PROFIT" in sr.upper():
            return "BELOW_MIN_PROFIT_THRESHOLD", sr
    if upper.startswith("AUTO-TRADING") or upper.startswith("ACTIVE"):
        return "ACTIVE", txt
    return "STANDBY", txt


def build_user_auto_trader_status(user_id: Optional[int], chain_id: Optional[int] = None) -> Dict[str, Any]:
    """Build complete auto-trader state and last skip/status reason payload for /api/status and UI badges."""
    has_user = isinstance(user_id, int) and user_id > 0
    user_settings = load_all_bot_settings(user_id=user_id) if has_user else {}
    global_mode = str(getattr(config, "TRADING_MODE", "MOCK")).upper()
    user_mode = str(user_settings.get("trading_mode", "") or global_mode).upper() if has_user else global_mode
    mode = user_mode if user_mode in ("MOCK", "TESTNET", "LIVE") else global_mode
    active_cid = int(chain_id if chain_id is not None else user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
    auto_enabled = bool(user_settings.get("auto_trade", user_settings.get("auto_trade_enabled", False))) if has_user else bool(getattr(config, "AUTO_TRADE_ENABLED", False))
    is_armed = bool(user_settings.get("live_trading_armed", False)) if has_user else bool(getattr(config, "LIVE_TRADING_ARMED", False))
    is_emerg = is_effective_emergency_stop(user_settings, mode=mode) if has_user else emergency_stop_active()
    exec_status = get_user_execution_status(user_id, chain_id=active_cid) if has_user else get_engine_status(chain_id=active_cid)
    last_res = get_user_last_trade_result(user_id) if has_user else None
    detail = dict(user_auto_trader_details.get(user_id) or {}) if has_user else {}

    if not auto_enabled:
        status_code, reason = "STANDBY", "Auto-Trade OFF"
    elif detail.get("status_code") and detail.get("execution_status") == exec_status:
        status_code = str(detail["status_code"])
        reason = str(detail.get("reason") or exec_status)
    else:
        status_code, reason = _derive_auto_status_code(exec_status, last_res)

    raw_trade_amt = (
        float(detail["effective_trade_amount"])
        if auto_enabled and detail.get("effective_trade_amount") and float(detail["effective_trade_amount"]) > 0
        else float((user_settings.get("trade_amount") if has_user else None) or getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0))
    )
    min_req = compute_required_net_profit_usdt(
        raw_trade_amt,
        user_settings=user_settings if has_user else None,
        trading_mode=mode,
    )
    min_pct_val = config.get_min_net_profit_pct(user_settings if has_user else None)

    with _auto_trader_start_lock:
        thread_alive = bool(_auto_trader_thread is not None and _auto_trader_thread.is_alive())

    active_sym_val = str(user_settings.get("symbol") or getattr(config, "SYMBOL", "WETH/USDC")) if has_user else str(getattr(config, "SYMBOL", "WETH/USDC"))
    resolved_quote = _resolve_active_quote_token(active_sym_val, fallback="USD")
    if reason:
        for tok in ("USDC", "USDT", "USD"):
            if f" {tok}" in reason:
                resolved_quote = tok
                break
    return {
        "auto_trade_enabled": auto_enabled,
        "auto_trader_running": thread_alive,
        "trading_mode": mode,
        "live_trading_armed": is_armed,
        "emergency_stop": is_emerg,
        "chain_id": active_cid,
        "symbol": active_sym_val,
        "quote_symbol": resolved_quote,
        "status_code": status_code,
        "reason": reason,
        "last_skip_reason": reason if status_code != "FILLED" else "",
        "execution_status": exec_status,
        "effective_trade_amount": detail.get("effective_trade_amount"),
        "wallet_stable_balance": detail.get("wallet_stable_balance"),
        "wallet_eth_balance": detail.get("wallet_eth_balance"),
        "min_profit_threshold": round(min_req, 6),
        "min_net_profit_pct": min_pct_val,
        "best_net_profit_usdt": detail.get("best_net_profit_usdt"),
        "updated_at": detail.get("updated_at") or utc_now_iso(),
    }


def clear_user_pending_signature_cache(user_id: Optional[int] = None) -> None:
    """Clear deduplication timestamps for PENDING_SIGNATURE audit log entries."""
    if user_id is None:
        _pending_signature_log_cache.clear()
        return
    stale = [k for k in _pending_signature_log_cache if k[0] == int(user_id)]
    for k in stale:
        _pending_signature_log_cache.pop(k, None)


def get_user_execution_status(user_id: int, chain_id: Optional[int] = None) -> str:
    """Return latest execution status strictly scoped to user_id with safe idle default."""
    if user_id in user_execution_statuses:
        return user_execution_statuses[user_id]
    return get_engine_status(chain_id=chain_id, user_id=user_id)


def get_user_last_trade_result(user_id: int) -> Optional[Dict[str, Any]]:
    """Return latest trade execution result strictly scoped to user_id."""
    return user_last_trade_results.get(user_id)


def record_execution_event(
    event_type: str,
    route: str,
    amount_in: float,
    net_profit: float,
    status: str,
    reason: str,
    tx_hash: str = "",
    *,
    user_id: Optional[int] = None
):
    """Record execution or skip event in rolling in-memory audit log strictly scoped to user_id."""
    if user_id is None:
        try:
            from flask import g
            if hasattr(g, "user_id") and isinstance(g.user_id, int):
                user_id = g.user_id
        except Exception:
            pass
    if not isinstance(user_id, int) or user_id <= 0:
        return

    global user_execution_audit_logs
    if user_id not in user_execution_audit_logs:
        user_execution_audit_logs[user_id] = []

    logs = user_execution_audit_logs[user_id]
    entry = {
        "id": len(logs) + 1,
        "timestamp": utc_now_iso(),
        "event_type": event_type,
        "route": route,
        "amount_in": round(float(amount_in), 2),
        "net_profit": round(float(net_profit), 4),
        "status": status,
        "reason": reason,
        "tx_hash": tx_hash or "",
        "user_id": user_id
    }
    logs.insert(0, entry)
    if len(logs) > MAX_AUDIT_LOGS:
        user_execution_audit_logs[user_id] = logs[:MAX_AUDIT_LOGS]


def get_engine_status(chain_id: Optional[int] = None, user_id: Optional[int] = None) -> str:
    """Return truthful engine state reflecting current environment, mode, and selected chain."""
    has_user = isinstance(user_id, int) and user_id > 0
    user_settings = load_all_bot_settings(user_id=user_id) if has_user else {}
    global_mode = getattr(config, "TRADING_MODE", "MOCK").upper()
    if has_user:
        user_mode = str(user_settings.get("trading_mode", "MOCK")).upper()
        mode = user_mode if user_mode in ("MOCK", "TESTNET", "LIVE") else global_mode
        is_emerg = is_effective_emergency_stop(user_settings, mode=mode)
    else:
        mode = global_mode
        is_emerg = emergency_stop_active()
    if is_emerg:
        return "BLOCKED - EMERGENCY STOP ACTIVE"

    if has_user and daily_loss_limit_reached(user_id=user_id, mode=mode):
        return "BLOCKED - DAILY LOSS LIMIT REACHED"

    if has_user:
        user_auto = bool(user_settings.get("auto_trade", user_settings.get("auto_trade_enabled", False)))
        if not user_auto:
            return "STANDBY - AUTO TRADE DISABLED"
    elif not getattr(config, "AUTO_TRADE_ENABLED", False):
        return "STANDBY - AUTO TRADE DISABLED"

    cid = chain_id if chain_id is not None else int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
    chain_info = config.CHAIN_REGISTRY.get(cid, {})
    is_testnet = bool(chain_info.get("is_testnet", False))
    chain_label = chain_info.get("label", f"Chain {cid}")
    is_armed = bool(user_settings.get("live_trading_armed", False)) if has_user else bool(getattr(config, "LIVE_TRADING_ARMED", False))
    user_wallet = str(user_settings.get("wallet_address", "")) if has_user else str(getattr(config, "WALLET_ADDRESS", ""))
    active_prefix = "AUTO-TRADING - ACTIVE" if has_user else "ACTIVE - SCANNING"

    if mode == "TESTNET":
        if not is_testnet:
            return f"STANDBY - CHAIN MISMATCH: Testnet mode active but {chain_label} is Mainnet (Switch to Sepolia)"
        if not is_armed:
            return "STANDBY - TESTNET TRADING NOT ARMED"
        has_signer = bool(getattr(config, "PRIVATE_KEY", "").strip()) or bool(user_wallet.strip())
        if not has_signer:
            return "STANDBY - CONNECT WALLET FOR TESTNET EXECUTION"
        return f"{active_prefix} {chain_label.upper()} POOLS"

    if mode == "LIVE":
        if is_testnet:
            return f"STANDBY - CHAIN MISMATCH: Live mode active but {chain_label} is Testnet (Switch to Mainnet)"
        if not is_armed:
            return "STANDBY - LIVE TRADING NOT ARMED"
        has_signer = bool(getattr(config, "PRIVATE_KEY", "").strip()) or bool(user_wallet.strip())
        if not has_signer:
            return "STANDBY - CONNECT WALLET FOR LIVE EXECUTION"
        return f"{active_prefix} {chain_label.upper()} POOLS"

    # MOCK mode
    return f"{active_prefix} {chain_label.upper()} POOLS (SIMULATION)"


_acquire_auto_trader_lock = acquire_auto_trader_lock
_auto_trader_thread: Optional[threading.Thread] = None
_auto_trader_start_lock = threading.Lock()
_stop_auto_trader_event = threading.Event()
_wake_auto_trader_event = threading.Event()


def _resolve_optional_user_id() -> Optional[int]:
    """Best-effort resolve authenticated user_id without rejecting unauthenticated callers."""
    try:
        raw_api_key = (request.headers.get("X-API-Key") or "").strip()
        if not raw_api_key:
            auth_hdr = (request.headers.get("Authorization") or "").strip()
            if auth_hdr.lower().startswith("bearer dex_"):
                raw_api_key = auth_hdr[7:].strip()
        if raw_api_key:
            key_info = database.authenticate_api_key(raw_api_key)
            if key_info and key_info.get("user_id"):
                return int(key_info["user_id"])
    except Exception:
        pass
    try:
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        raw_token = request.cookies.get(cookie_name)
        if raw_token:
            session_info = validate_session_token(raw_token)
            if session_info and session_info.get("user_id"):
                return int(session_info["user_id"])
    except Exception:
        pass
    return None


def _get_chain_supported_pairs(chain_id: int) -> List[str]:
    """Return ordered list of supported trading pairs for a chain."""
    chain_info = config.CHAIN_REGISTRY.get(chain_id, {})
    pairs = chain_info.get("supported_pairs") or chain_info.get("pairs") or []
    return [str(p) for p in pairs if p and "/" in str(p)]


def _resolve_pair_selection(
    chain_id: int,
    user_settings: Optional[Dict[str, Any]] = None,
    requested_symbol: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve effective active pair, pair_mode ('auto' vs 'manual'), and scan_all_pairs flag."""
    user_settings = user_settings or {}
    supported_pairs = _get_chain_supported_pairs(chain_id)
    chain_info = config.CHAIN_REGISTRY.get(chain_id, {})
    chain_default = str(chain_info.get("default_symbol") or getattr(config, "SYMBOL", "WETH/USDT")).strip()
    if supported_pairs and chain_default not in supported_pairs:
        chain_default = supported_pairs[0]

    stored_pair_mode = str(user_settings.get("pair_mode", "")).strip().lower()
    if stored_pair_mode not in ("auto", "manual"):
        stored_pair_mode = "auto" if chain_id == 42161 else "manual"

    stored_symbol = str(user_settings.get("symbol") or "").strip()
    if stored_symbol.upper() == "AUTO":
        stored_pair_mode = "auto"
        stored_symbol = chain_default
    elif not stored_symbol or "/" not in stored_symbol:
        stored_symbol = chain_default

    req_sym = str(requested_symbol or "").strip()
    if req_sym:
        if req_sym.upper() == "AUTO":
            return {
                "pair_mode": "auto",
                "scan_all_pairs": (chain_id == 42161 or len(supported_pairs) > 1),
                "analyze_symbol": None if chain_id == 42161 else stored_symbol,
                "active_symbol": stored_symbol,
                "supported_pairs": supported_pairs,
            }
        return {
            "pair_mode": "manual",
            "scan_all_pairs": False,
            "analyze_symbol": req_sym,
            "active_symbol": req_sym,
            "supported_pairs": supported_pairs,
        }

    if stored_pair_mode == "auto":
        return {
            "pair_mode": "auto",
            "scan_all_pairs": (chain_id == 42161 or len(supported_pairs) > 1),
            "analyze_symbol": None if chain_id == 42161 else stored_symbol,
            "active_symbol": stored_symbol,
            "supported_pairs": supported_pairs,
        }

    return {
        "pair_mode": "manual",
        "scan_all_pairs": False,
        "analyze_symbol": stored_symbol,
        "active_symbol": stored_symbol,
        "supported_pairs": supported_pairs,
    }


def _apply_preferred_route(
    market: Optional[Dict[str, Any]],
    buy_dex: str = "",
    sell_dex: str = "",
    symbol: str = "",
    *,
    user_settings: Optional[Dict[str, Any]] = None,
    chain_id: Optional[int] = None,
) -> None:
    """If an explicit (buy_dex, sell_dex) route matches an evaluated opportunity, pin it as best_route."""
    if not isinstance(market, dict) or not buy_dex or not sell_dex:
        return
    eff_cid = int(chain_id if chain_id is not None else market.get("chain_id") or getattr(config, "CHAIN_ID", 42161))
    chain_has_v3 = len(config.CHAIN_REGISTRY.get(eff_cid, {}).get("v3_protocols") or {}) >= 2
    if config.get_low_fee_v3_only(user_settings) and chain_has_v3:
        if config.is_v2_dex_name(buy_dex, chain_id=eff_cid) or config.is_v2_dex_name(sell_dex, chain_id=eff_cid):
            return
    opps = market.get("opportunities") or []
    for opp in opps:
        if opp.get("buy_dex") == buy_dex and opp.get("sell_dex") == sell_dex:
            if not symbol or opp.get("token_pair") == symbol:
                market["best_route"] = opp
                market["spread_usdt"] = opp.get("spread_usdt", market.get("spread_usdt", 0.0))
                market["spread_pct"] = opp.get("spread_pct", market.get("spread_pct", 0.0))
                market["is_profitable"] = opp.get("is_profitable", market.get("is_profitable", False))
                market["net_profit_usdt"] = opp.get("net_profit_usdt", market.get("net_profit_usdt", 0.0))
                market["token_pair"] = opp.get("token_pair", market.get("token_pair", ""))
                return


_auto_cycle_lock = threading.Lock()


def run_auto_trader_cycle() -> Dict[str, Any]:
    """Execute one strictly isolated per-user background auto-trade cycle (MOCK + armed LIVE)."""
    with _auto_cycle_lock:
        return _run_auto_trader_cycle_locked()


def _run_auto_trader_cycle_locked() -> Dict[str, Any]:
    if getattr(config, "GLOBAL_AUTO_TRADE_KILLSWITCH", False):
        return {"ran": False, "reason": "GLOBAL_KILLSWITCH", "executed": [], "skipped": []}

    executed = []
    skipped = []
    user_ids = get_auto_trade_enabled_users()

    for uid in user_ids:
        try:
            user_settings = load_all_bot_settings(user_id=uid)
            if not user_settings:
                _set_auto_trader_status(uid, "STANDBY - MISSING USER SETTINGS", "STANDBY", "Missing user settings")
                skipped.append((uid, "MISSING_SETTINGS"))
                continue

            if not bool(user_settings.get("auto_trade", user_settings.get("auto_trade_enabled", False))):
                _set_auto_trader_status(uid, "STANDBY - AUTO TRADE DISABLED", "STANDBY", "Auto-Trade OFF")
                continue

            user_mode = str(user_settings.get("trading_mode", "MOCK")).upper()
            if user_mode not in ("MOCK", "TESTNET", "LIVE"):
                user_mode = "MOCK"

            # Per-user safety: MOCK checks per-user emergency_stop; LIVE/TESTNET checks both global + per-user
            if bool(user_settings.get("emergency_stop", True)) or is_effective_emergency_stop(user_settings, mode=user_mode):
                _set_auto_trader_status(uid, "BLOCKED - EMERGENCY STOP ACTIVE", "EMERGENCY_STOP_ACTIVE", "Emergency stop is active")
                skipped.append((uid, "EMERGENCY_STOP"))
                continue

            raw_cid = user_settings.get("chain_id")
            if raw_cid is None or str(raw_cid).strip() == "":
                cid = int(getattr(config, "CHAIN_ID", 8453))
            else:
                try:
                    cid = int(raw_cid)
                except (TypeError, ValueError):
                    cid = 0
            if cid not in config.CHAIN_REGISTRY:
                _set_auto_trader_status(uid, "STANDBY - INVALID USER CHAIN OR SYMBOL", "STANDBY", "Invalid chain configuration")
                skipped.append((uid, "INVALID_CONFIG"))
                continue

            pair_sel = _resolve_pair_selection(cid, user_settings)
            symbol_str = pair_sel["active_symbol"]
            if "/" not in symbol_str:
                _set_auto_trader_status(uid, "STANDBY - INVALID USER CHAIN OR SYMBOL", "STANDBY", "Invalid symbol configuration")
                skipped.append((uid, "INVALID_CONFIG"))
                continue

            is_testnet_chain = bool(config.CHAIN_REGISTRY[cid].get("is_testnet", False))
            if user_mode in ("LIVE", "TESTNET"):
                if not bool(user_settings.get("live_trading_armed", False)):
                    _set_auto_trader_status(uid, f"STANDBY - {user_mode} TRADING NOT ARMED", "NOT_ARMED", f"{user_mode} trading not armed")
                    skipped.append((uid, f"{user_mode}_NOT_ARMED"))
                    continue
                if user_mode == "LIVE" and is_testnet_chain:
                    _set_auto_trader_status(uid, "STANDBY - CHAIN MISMATCH (TESTNET SELECTED FOR LIVE)", "STANDBY", "Testnet selected while LIVE mode active")
                    skipped.append((uid, "CHAIN_MISMATCH"))
                    continue
                if user_mode == "TESTNET" and not is_testnet_chain:
                    _set_auto_trader_status(uid, "STANDBY - CHAIN MISMATCH (MAINNET SELECTED FOR TESTNET)", "STANDBY", "Mainnet selected while TESTNET mode active")
                    skipped.append((uid, "CHAIN_MISMATCH"))
                    continue

            if daily_loss_limit_reached(user_id=uid, mode=user_mode):
                _set_auto_trader_status(uid, "BLOCKED - DAILY LOSS LIMIT REACHED", "DAILY_LOSS_LIMIT", "Daily loss limit reached")
                record_execution_event(
                    event_type="CIRCUIT_BREAKER",
                    route=symbol_str,
                    amount_in=0.0,
                    net_profit=0.0,
                    status="BLOCKED",
                    reason="Daily net loss limit reached",
                    user_id=uid,
                )
                skipped.append((uid, "DAILY_LOSS_LIMIT"))
                continue

            min_trade_req = float(getattr(config, "MIN_TRADE_AMOUNT", 0.0001))
            raw_req_amt = user_settings.get("trade_amount")
            req_amt_f = float(raw_req_amt if raw_req_amt is not None else getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0))
            max_cap = float(getattr(config, "MAX_TRADE_AMOUNT", 20.0))
            if user_settings.get("max_trade_amount") is not None:
                try:
                    u_cap = float(user_settings["max_trade_amount"])
                    if u_cap > 0:
                        max_cap = min(max_cap, u_cap)
                except (TypeError, ValueError):
                    pass

            effective_amt = max(min_trade_req, min(req_amt_f, max_cap))
            wallet_stable_bal: Optional[float] = None
            wallet_eth_bal: Optional[float] = None

            if user_mode in ("LIVE", "TESTNET"):
                user_wallet_addr = str(user_settings.get("wallet_address") or "").strip()
                import wallet_manager as _wm
                if "Mock" in type(get_wallet_balances).__name__:
                    wb_auto = get_wallet_balances(wallet_address=user_wallet_addr or None, chain_id=cid, user_id=uid)
                else:
                    wb_auto = _wm.get_wallet_balances(wallet_address=user_wallet_addr or None, chain_id=cid, user_id=uid)
                wallet_stable_bal = float(wb_auto.get("total_stable_usdt", 0.0))
                wallet_eth_bal = float(wb_auto.get("eth", 0.0))
                wb_rpc_failed_cold = bool(wb_auto.get("rpc_error") and wb_auto.get("source") == "rpc-error")
                if not wb_auto.get("is_connected") or not wb_auto.get("wallet_address"):
                    _set_auto_trader_status(
                        uid,
                        "INSUFFICIENT BALANCE: No Web3 wallet connected for LIVE execution",
                        "INSUFFICIENT_WALLET_BALANCE",
                        "Wallet disconnected",
                        effective_trade_amount=0.0,
                        wallet_stable_balance=wallet_stable_bal,
                        wallet_eth_balance=wallet_eth_bal,
                    )
                    skipped.append((uid, "INSUFFICIENT_WALLET_BALANCE"))
                    continue
                if wallet_stable_bal < min_trade_req:
                    if wb_rpc_failed_cold and "usdt" in (wb_auto.get("failed_legs") or []) and "usdc" in (wb_auto.get("failed_legs") or []):
                        _set_auto_trader_status(
                            uid,
                            "STANDBY - RPC BALANCE CHECK RETRYING",
                            "RPC_RETRY",
                            "Transient RPC balance timeout; retrying next cycle",
                            effective_trade_amount=effective_amt,
                            wallet_stable_balance=wallet_stable_bal,
                            wallet_eth_balance=wallet_eth_bal,
                        )
                        skipped.append((uid, "RPC_BALANCE_RETRY"))
                        continue
                    _set_auto_trader_status(
                        uid,
                        f"INSUFFICIENT BALANCE: Wallet has ${wallet_stable_bal:.4f} USDC/USDT",
                        "INSUFFICIENT_WALLET_BALANCE",
                        f"Wallet USDC/USDT ${wallet_stable_bal:.4f} below minimum ${min_trade_req:.4f}",
                        effective_trade_amount=0.0,
                        wallet_stable_balance=wallet_stable_bal,
                        wallet_eth_balance=wallet_eth_bal,
                    )
                    skipped.append((uid, "INSUFFICIENT_WALLET_BALANCE"))
                    continue
                if wallet_eth_bal < 0.0001:
                    if wb_rpc_failed_cold and "eth" in (wb_auto.get("failed_legs") or []):
                        _set_auto_trader_status(
                            uid,
                            "STANDBY - RPC BALANCE CHECK RETRYING",
                            "RPC_RETRY",
                            "Transient RPC ETH gas check timeout; retrying next cycle",
                            effective_trade_amount=effective_amt,
                            wallet_stable_balance=wallet_stable_bal,
                            wallet_eth_balance=wallet_eth_bal,
                        )
                        skipped.append((uid, "RPC_BALANCE_RETRY"))
                        continue
                    _set_auto_trader_status(
                        uid,
                        f"INSUFFICIENT BALANCE: Wallet has {wallet_eth_bal:.6f} ETH for gas",
                        "INSUFFICIENT_WALLET_BALANCE",
                        f"Low ETH gas balance ({wallet_eth_bal:.6f} ETH)",
                        effective_trade_amount=0.0,
                        wallet_stable_balance=wallet_stable_bal,
                        wallet_eth_balance=wallet_eth_bal,
                    )
                    skipped.append((uid, "INSUFFICIENT_WALLET_BALANCE"))
                    continue
                # Clamp trade size safely to available wallet balance and cap instead of skipping when requested amount (e.g. $50) exceeds balance
                effective_amt = calculate_dynamic_trade_amount(
                    wallet_stable_bal,
                    requested_amount=req_amt_f,
                    max_trade_amount=max_cap,
                )
                if effective_amt < min_trade_req:
                    _set_auto_trader_status(
                        uid,
                        f"INSUFFICIENT BALANCE: Clamped trade size ${effective_amt:.4f} below minimum",
                        "INSUFFICIENT_WALLET_BALANCE",
                        "Clamped trade size below minimum",
                        effective_trade_amount=effective_amt,
                        wallet_stable_balance=wallet_stable_bal,
                        wallet_eth_balance=wallet_eth_bal,
                    )
                    skipped.append((uid, "INSUFFICIENT_WALLET_BALANCE"))
                    continue

            market = analyze_market(
                custom_amount=effective_amt,
                chain_id=cid,
                user_id=uid,
                symbol=pair_sel["analyze_symbol"],
                trading_mode=user_mode,
                scan_all_pairs=pair_sel["scan_all_pairs"],
            )
            if pair_sel["pair_mode"] == "manual":
                _apply_preferred_route(
                    market,
                    buy_dex=str(user_settings.get("preferred_buy_dex") or ""),
                    sell_dex=str(user_settings.get("preferred_sell_dex") or ""),
                    symbol=pair_sel["active_symbol"],
                )
            best = (market or {}).get("best_route") or {}
            if best.get("profitability_status") == "UNREALISTIC_SPREAD_GUARD" or best.get("unrealistic_spread_guard"):
                _set_auto_trader_status(
                    uid,
                    f"BLOCKED - UNREALISTIC_SPREAD_GUARD ({float(best.get('spread_pct', 0.0)):.2f}%)",
                    "UNREALISTIC_SPREAD_GUARD",
                    f"Spread {float(best.get('spread_pct', 0.0)):.2f}% exceeded sanity cap",
                    effective_trade_amount=effective_amt,
                    wallet_stable_balance=wallet_stable_bal,
                    wallet_eth_balance=wallet_eth_bal,
                )
                skipped.append((uid, "UNREALISTIC_SPREAD_GUARD"))
                continue

            min_prof_req = compute_required_net_profit_usdt(
                effective_amt,
                user_settings=user_settings,
                trading_mode=user_mode,
            )
            np = float(best.get("net_profit_usdt", 0.0))

            if best.get("is_illiquid") or str(best.get("profitability_status") or "").upper() == "ILLIQUID":
                liq_cand = next(
                    (
                        opp for opp in (market.get("opportunities") or [])
                        if opp.get("is_profitable")
                        and not opp.get("is_illiquid")
                        and (user_mode not in ("LIVE", "TESTNET") or opp.get("execution_status") != "QUOTE_ONLY")
                    ),
                    None,
                )
                if not liq_cand:
                    min_liq_req = config.get_min_pool_liquidity_usd(user_settings)
                    _set_auto_trader_status(
                        uid,
                        f"STANDBY - ILLIQUID POOL (< ${min_liq_req:,.0f} TVL)",
                        "ILLIQUID_POOL",
                        f"Pool liquidity below minimum ${min_liq_req:,.0f} USD",
                        effective_trade_amount=effective_amt,
                        wallet_stable_balance=wallet_stable_bal,
                        wallet_eth_balance=wallet_eth_bal,
                        min_profit_threshold=min_prof_req,
                        best_net_profit_usdt=np if best else 0.0,
                    )
                    skipped.append((uid, "ILLIQUID_POOL"))
                    continue
                market = {**market, "best_route": liq_cand, **{k: liq_cand[k] for k in ("buy_dex", "sell_dex", "token_pair", "net_profit_usdt", "amount_in") if k in liq_cand}}
                best = liq_cand
                np = float(best.get("net_profit_usdt", 0.0))

            low_fee_v3_only = config.get_low_fee_v3_only(user_settings)
            chain_has_v3 = len(config.CHAIN_REGISTRY.get(cid, {}).get("v3_protocols") or {}) >= 2
            if (
                low_fee_v3_only
                and chain_has_v3
                and best
                and (
                    config.is_v2_dex_name(best.get("buy_dex"), chain_id=cid)
                    or config.is_v2_dex_name(best.get("sell_dex"), chain_id=cid)
                )
            ):
                v3_cand = next(
                    (
                        opp for opp in (market.get("opportunities") or [])
                        if opp.get("is_profitable")
                        and not opp.get("is_illiquid")
                        and not config.is_v2_dex_name(opp.get("buy_dex"), opp, chain_id=cid)
                        and not config.is_v2_dex_name(opp.get("sell_dex"), opp, chain_id=cid)
                        and (user_mode not in ("LIVE", "TESTNET") or opp.get("execution_status") != "QUOTE_ONLY")
                    ),
                    None,
                )
                if not v3_cand:
                    _set_auto_trader_status(
                        uid,
                        "STANDBY - V2 ROUTE EXCLUDED (LOW-FEE V3 ONLY)",
                        "LOW_FEE_V3_ONLY_FILTER",
                        "Skipped *_V2 route (Low-Fee V3 Pools Only active)",
                        effective_trade_amount=effective_amt,
                        wallet_stable_balance=wallet_stable_bal,
                        wallet_eth_balance=wallet_eth_bal,
                        min_profit_threshold=min_prof_req,
                        best_net_profit_usdt=np if best else 0.0,
                    )
                    skipped.append((uid, "LOW_FEE_V3_ONLY"))
                    continue
                market = {**market, "best_route": v3_cand, **{k: v3_cand[k] for k in ("buy_dex", "sell_dex", "token_pair", "net_profit_usdt", "amount_in") if k in v3_cand}}
                best = v3_cand
                np = float(best.get("net_profit_usdt", 0.0))

            if not market or not market.get("arbitrage_available", True) or not market.get("is_profitable"):
                _scan_quote_sym = _resolve_active_quote_token((best or {}).get("token_pair") or (market or {}).get("token_pair") or symbol_str)
                _set_auto_trader_status(
                    uid,
                    f"AUTO-TRADING - SCANNING POOLS (BELOW MIN PROFIT: ${np:+.4f} < ${min_prof_req:.4f} {_scan_quote_sym})",
                    "BELOW_MIN_PROFIT_THRESHOLD" if best else "NO_PROFITABLE_SPREAD",
                    f"Net ${np:+.4f} < Min ${min_prof_req:.4f} {_scan_quote_sym}" if best else "No profitable cross-DEX spread",
                    effective_trade_amount=effective_amt,
                    wallet_stable_balance=wallet_stable_bal,
                    wallet_eth_balance=wallet_eth_bal,
                    min_profit_threshold=min_prof_req,
                    best_net_profit_usdt=np if best else 0.0,
                )
                skipped.append((uid, "NO_PROFITABLE_OPPORTUNITY"))
                continue

            if user_mode in ("LIVE", "TESTNET") and best.get("execution_status") == "QUOTE_ONLY":
                exec_cand = next(
                    (
                        opp for opp in (market.get("opportunities") or [])
                        if opp.get("is_profitable") and opp.get("execution_status") != "QUOTE_ONLY"
                    ),
                    None,
                )
                if not exec_cand:
                    _set_auto_trader_status(
                        uid,
                        "STANDBY - V3 ROUTE IS QUOTE_ONLY",
                        "QUOTE_ONLY",
                        "V3 adapter required",
                        effective_trade_amount=effective_amt,
                        wallet_stable_balance=wallet_stable_bal,
                        wallet_eth_balance=wallet_eth_bal,
                    )
                    skipped.append((uid, "QUOTE_ONLY"))
                    continue
                market = {**market, "best_route": exec_cand, **{k: exec_cand[k] for k in ("buy_dex", "sell_dex", "token_pair", "net_profit_usdt", "amount_in") if k in exec_cand}}
                best = exec_cand
                np = float(best.get("net_profit_usdt", 0.0))

            route_name = f"{best.get('buy_dex', 'Uniswap_V2')} -> {best.get('sell_dex', 'SushiSwap_V2')}"
            amt = float(effective_amt or best.get("amount_in", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0)))
            min_prof_req = compute_required_net_profit_usdt(
                amt,
                user_settings=user_settings,
                trading_mode=user_mode,
            )
            if np <= 0 or np < min_prof_req:
                _loop_quote_sym = _resolve_active_quote_token(best.get("token_pair") or symbol_str)
                _set_auto_trader_status(
                    uid,
                    f"AUTO-TRADING - SCANNING POOLS (BELOW MIN PROFIT: ${np:+.4f} < ${min_prof_req:.4f} {_loop_quote_sym})",
                    "BELOW_MIN_PROFIT_THRESHOLD",
                    f"Net ${np:+.4f} < Min ${min_prof_req:.4f} {_loop_quote_sym}",
                    effective_trade_amount=amt,
                    wallet_stable_balance=wallet_stable_bal,
                    wallet_eth_balance=wallet_eth_bal,
                    min_profit_threshold=min_prof_req,
                    best_net_profit_usdt=np,
                )
                skipped.append((uid, "BELOW_MIN_PROFIT"))
                continue

            # Non-custodial LIVE/TESTNET user without server PRIVATE_KEY records PENDING_SIGNATURE
            has_server_key = bool(str(getattr(config, "PRIVATE_KEY", "") or "").strip())
            if user_mode in ("LIVE", "TESTNET") and not has_server_key:
                pair_sym = str(best.get("token_pair") or symbol_str)
                buy_dex_name = str(best.get("buy_dex") or "")
                sell_dex_name = str(best.get("sell_dex") or "")
                _set_auto_trader_status(
                    uid,
                    "PENDING_SIGNATURE - METAMASK SIGNING REQUIRED",
                    "PENDING_SIGNATURE",
                    f"Awaiting MetaMask signature ({pair_sym} +${np:.4f})",
                    effective_trade_amount=amt,
                    wallet_stable_balance=wallet_stable_bal,
                    wallet_eth_balance=wallet_eth_bal,
                    min_profit_threshold=min_prof_req,
                    best_net_profit_usdt=np,
                )
                user_last_trade_results[uid] = {
                    "success": False,
                    "status": "PENDING_SIGNATURE",
                    "requires_wallet_signature": True,
                    "message": "Profitable opportunity ready; awaiting non-custodial MetaMask signature.",
                    "route": route_name,
                    "buy_dex": buy_dex_name,
                    "sell_dex": sell_dex_name,
                    "token_pair": pair_sym,
                    "symbol": pair_sym,
                    "amount_in": amt,
                    "chain_id": cid,
                    "net_profit": np,
                    "timestamp": utc_now_iso(),
                }
                pending_key = (int(uid), int(cid), pair_sym, buy_dex_name, sell_dex_name)
                now_ts = time.time()
                last_logged_ts = _pending_signature_log_cache.get(pending_key, 0.0)
                if (now_ts - last_logged_ts) >= PENDING_SIGNATURE_LOG_COOLDOWN_SEC:
                    record_execution_event(
                        event_type="PENDING_SIGNATURE",
                        route=f"{route_name} ({pair_sym})" if pair_sym else route_name,
                        amount_in=amt,
                        net_profit=np,
                        status="PENDING_SIGNATURE",
                        reason="Non-custodial LIVE opportunity detected; MetaMask signature required.",
                        user_id=uid,
                    )
                    _pending_signature_log_cache[pending_key] = now_ts
                skipped.append((uid, "PENDING_SIGNATURE"))
                continue

            pair_exec = str(best.get("token_pair") or symbol_str)
            _set_auto_trader_status(
                uid,
                f"EXECUTING - {pair_exec} ({route_name})",
                "EXECUTING",
                f"Executing {pair_exec} (${amt:.2f}, Est. +${np:.4f})",
                effective_trade_amount=amt,
                wallet_stable_balance=wallet_stable_bal,
                wallet_eth_balance=wallet_eth_bal,
                min_profit_threshold=min_prof_req,
                best_net_profit_usdt=np,
            )

            result = execute_real_trade(market, custom_amount=amt, is_manual=False, user_id=uid)
            user_last_trade_results[uid] = result

            if result.get("success"):
                clear_user_pending_signature_cache(uid)
                t = result.get("trade", {})
                realized_np = float(t.get("net_profit", np))
                _exec_q = _resolve_active_quote_token(pair_exec)
                _set_auto_trader_status(
                    uid,
                    "ATOMIC TRADE FILLED",
                    "FILLED",
                    f"Filled {pair_exec} (+${realized_np:.4f} {_exec_q})",
                    effective_trade_amount=amt,
                    wallet_stable_balance=wallet_stable_bal,
                    wallet_eth_balance=wallet_eth_bal,
                    min_profit_threshold=min_prof_req,
                    best_net_profit_usdt=realized_np,
                )
                record_execution_event(
                    event_type="TRADE_FILLED",
                    route=route_name,
                    amount_in=amt,
                    net_profit=np,
                    status="FILLED",
                    reason=f"Profit: +${realized_np:.4f} {_exec_q}",
                    tx_hash=t.get("tx_hash", ""),
                    user_id=uid,
                )
                executed.append(uid)
            else:
                reason = result.get("skip_reason") or result.get("message") or "Trade skipped"
                status_label = str(result.get("status", "SKIPPED"))
                up_reason = reason.upper()
                if "INSUFFICIENT" in up_reason or "BALANCE" in status_label.upper():
                    err_code = "INSUFFICIENT_WALLET_BALANCE"
                elif "PROFIT" in up_reason:
                    err_code = "BELOW_MIN_PROFIT_THRESHOLD"
                else:
                    err_code = status_label.replace(" ", "_")
                _set_auto_trader_status(
                    uid,
                    f"{status_label}: {reason}",
                    err_code,
                    reason,
                    effective_trade_amount=amt,
                    wallet_stable_balance=wallet_stable_bal,
                    wallet_eth_balance=wallet_eth_bal,
                    min_profit_threshold=min_prof_req,
                    best_net_profit_usdt=np,
                )
                record_execution_event(
                    event_type="TRADE_SKIPPED" if "SKIP" in status_label else "TRADE_FAILED",
                    route=route_name,
                    amount_in=amt,
                    net_profit=np,
                    status="SKIPPED" if "SKIP" in status_label else "FAILED",
                    reason=reason,
                    user_id=uid,
                )
                skipped.append((uid, status_label))
        except Exception as user_err:
            print(f"[DEX Auto-Trader Error][user={uid}]: {user_err}", flush=True)
            skipped.append((uid, "ERROR"))

    return {"ran": True, "executed": executed, "skipped": skipped, "timestamp": utc_now_iso()}


def start_background_auto_trader() -> bool:
    global _auto_trader_thread
    with _auto_trader_start_lock:
        if _auto_trader_thread is not None and _auto_trader_thread.is_alive():
            return False

        if not acquire_auto_trader_lock():
            return False

        _stop_auto_trader_event.clear()
        _wake_auto_trader_event.clear()

    def auto_trader_loop():
        print("[DEX Auto-Trader] Background loop started.", flush=True)

        while not _stop_auto_trader_event.is_set():
            try:
                run_auto_trader_cycle()
            except Exception as err:
                print(f"[DEX Auto-Trader Error]: {err}", flush=True)

            _wake_auto_trader_event.wait(getattr(config, "REFRESH_INTERVAL", 2))
            _wake_auto_trader_event.clear()

    def auto_trader_runner():
        global _auto_trader_thread
        try:
            auto_trader_loop()
        finally:
            release_auto_trader_lock()
            with _auto_trader_start_lock:
                if _auto_trader_thread is threading.current_thread():
                    _auto_trader_thread = None
            print("[DEX Auto-Trader] Background loop stopped and lock released.", flush=True)

    with _auto_trader_start_lock:
        t = threading.Thread(target=auto_trader_runner, daemon=True, name="DexAutoTraderThread")
        _auto_trader_thread = t
        t.start()
    return True


def stop_background_auto_trader(timeout: float = 3.0) -> bool:
    """Gracefully signal the background auto-trader loop to stop and release lock."""
    global _auto_trader_thread
    _stop_auto_trader_event.set()
    _wake_auto_trader_event.set()
    if _auto_trader_thread and _auto_trader_thread.is_alive():
        _auto_trader_thread.join(timeout=timeout)
    with _auto_trader_start_lock:
        _auto_trader_thread = None
    release_auto_trader_lock()
    return True


if "pytest" not in sys.modules:
    start_background_auto_trader()


# =====================================================
# API AUTHENTICATION & SECURITY GUARDS
# =====================================================

def extract_token_from_request() -> str:
    """Extract and sanitize token from Authorization or fallback headers.

    Supports:
    - Authorization: Bearer <token> (case-insensitive scheme, handles multiple spaces/tabs)
    - Enclosing quotes stripping (e.g. "token" or 'token')
    - Fallback headers: X-API-Token, X-API-Key, X-Auth-Token
    Never logs or exposes the extracted token value.
    """
    raw_header = request.headers.get("Authorization", "").strip()
    token = ""
    if raw_header:
        if len(raw_header) > 4096:
            return ""
        bearer_match = re.match(r"^[Bb][Ee][Aa][Rr][Ee][Rr]\s+(.+)$", raw_header)
        if bearer_match:
            token = bearer_match.group(1).strip()
        elif raw_header.lower() in ("bearer", "bearer "):
            token = ""
        else:
            token = raw_header

    if not token:
        raw_fallback = (
            request.headers.get("X-API-Token")
            or request.headers.get("X-API-Key")
            or request.headers.get("X-Auth-Token")
            or ""
        ).strip()
        if len(raw_fallback) <= 4096:
            token = raw_fallback

    # Strip enclosing quotes if present (e.g. from env files or copy-paste)
    if (token.startswith('"') and token.endswith('"') and len(token) >= 2) or \
       (token.startswith("'") and token.endswith("'") and len(token) >= 2):
        token = token[1:-1].strip()

    return token


def is_valid_token(token: str, expected_token: str) -> bool:
    """Safely validate token against expected_token in constant time."""
    if not token or not expected_token:
        return False
    if len(token) > 4096 or len(expected_token) > 4096:
        return False

    # Primary constant-time comparison
    if hmac.compare_digest(token, expected_token):
        return True

    # Safely handle percent-encoded tokens without denial-of-service risk
    if "%" in token and len(token) <= 1024:
        try:
            unquoted = urllib.parse.unquote(token)
            if hmac.compare_digest(unquoted, expected_token):
                return True
        except Exception:
            pass

    return False


def require_api_auth(f=None, *, methods=None):
    """Secure API Authentication Decorator.

    Enforces Bearer token authentication against config.API_AUTH_TOKEN (from .env).
    Safely rejects unauthorized requests with HTTP 401 (missing/unconfigured)
    or HTTP 403 (invalid token) using constant-time comparison to prevent timing attacks.
    Never exposes API tokens, private keys, or internal details in responses or logs.
    """
    if f is None:
        return lambda fn: require_api_auth(fn, methods=methods)

    @functools.wraps(f)
    def decorated_function(*args, **kwargs):
        # Allow CORS preflight OPTIONS requests without credentials from allowed origins
        if request.method == "OPTIONS":
            origin = request.headers.get("Origin")
            if origin and not is_cors_origin_allowed(origin):
                return jsonify({
                    "success": False,
                    "message": "Forbidden: CORS origin not allowed."
                }), 403
            return jsonify({"success": True}), 200

        if methods and request.method not in methods:
            return f(*args, **kwargs)

        expected_token = (
            getattr(config, "API_AUTH_TOKEN", "") or os.environ.get("API_AUTH_TOKEN", "")
        ).strip()

        if not expected_token:
            return jsonify({
                "success": False,
                "message": "Unauthorized: API_AUTH_TOKEN is not configured on the server."
            }), 401

        token = extract_token_from_request()

        if not token:
            return jsonify({
                "success": False,
                "message": "Unauthorized: Missing Authorization header (expected 'Authorization: Bearer <API_AUTH_TOKEN>')."
            }), 401

        if not is_valid_token(token, expected_token):
            return jsonify({
                "success": False,
                "message": "Forbidden: Invalid API authentication token."
            }), 403

        return f(*args, **kwargs)

    return decorated_function


def is_request_authenticated() -> bool:
    """Return True if the current request presents a valid API token."""
    expected_token = (
        getattr(config, "API_AUTH_TOKEN", "") or os.environ.get("API_AUTH_TOKEN", "")
    ).strip()
    if not expected_token:
        return False
    token = extract_token_from_request()
    return is_valid_token(token, expected_token)


def mask_sensitive_address(addr: str) -> str:
    """Redact or mask a sensitive blockchain address when unauthenticated."""
    if not addr:
        return ""
    if len(addr) >= 10:
        return f"{addr[:6]}...{addr[-4:]} [REDACTED]"
    return "[REDACTED]"


# =====================================================
# MULTI-USER AUTHENTICATION API ROUTES (PHASE 3)
# =====================================================


@app.route("/api/auth/csrf", methods=["GET"])
def auth_csrf_api():
    """Issue pre-auth CSRF nonce cookie and matching HMAC token."""
    nonce, csrf_token = generate_pre_auth_csrf()
    resp = jsonify({"success": True, "csrf_token": csrf_token})
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.set_cookie(
        "pre_csrf",
        nonce,
        httponly=True,
        samesite="Lax",
        secure=getattr(config, "SESSION_COOKIE_SECURE", False),
        max_age=1800,
        path="/"
    )
    return resp, 200


@app.route("/api/auth/register", methods=["POST"])
def auth_register_api():
    """Register a new user identity with safe defaults and atomic rate limiting."""
    # 1. Strict Origin verification
    if not validate_strict_origin(request):
        return jsonify({"success": False, "message": "Forbidden: Invalid origin."}), 403

    # 2. Pre-auth CSRF verification (checked before rate-limit consumption so stale-CSRF auto-retries never burn attempts)
    if not verify_pre_auth_csrf(request):
        return jsonify({"success": False, "message": "Forbidden: Invalid or missing CSRF token."}), 403

    if not bool(getattr(config, "ALLOW_REGISTRATION", False)):
        return jsonify({"success": False, "message": "Open registration is disabled."}), 403

    # 3. Atomic registration rate limit consumption (every verified submission consumes an attempt)
    client_ip = get_client_ip(request)
    ip_hash = hashlib.sha256(client_ip.encode("utf-8")).hexdigest()
    allowed, retry_after = database.check_and_record_registration_attempt_atomic(
        ip_hash,
        max_allowed=getattr(config, "AUTH_MAX_REGISTRATION_ATTEMPTS_PER_IP", 3),
        window_seconds=getattr(config, "AUTH_REGISTRATION_WINDOW_SECONDS", 3600),
        lockout_seconds=getattr(config, "AUTH_REGISTRATION_WINDOW_SECONDS", 3600)
    )
    if not allowed:
        resp = jsonify({"success": False, "message": "Too many registration attempts from this IP. Please try again later."})
        if retry_after:
            resp.headers["Retry-After"] = str(retry_after)
        return resp, 429

    # 4. Input parsing & validation
    data = request.get_json(silent=True) or {}
    username = str(data.get("username", "")).strip()
    raw_email = data.get("email")
    email = (str(raw_email).strip() if raw_email is not None else "") or None
    password = str(data.get("password", ""))

    valid_user, user_err = validate_username(username)
    if not valid_user:
        return jsonify({"success": False, "message": user_err}), 400

    valid_pwd, pwd_err = validate_password_nist(password, username=username, email=email or "")
    if not valid_pwd:
        return jsonify({"success": False, "message": pwd_err}), 400

    # 5. Atomic provisioning
    pwd_hash = hash_password(password)
    try:
        user = database.register_user_atomic(username, email, pwd_hash)
    except sqlite3.IntegrityError as e:
        err_msg = str(e).lower()
        if "username" in err_msg or "users.username" in err_msg:
            return jsonify({"success": False, "message": "Username is already registered."}), 409
        if "email" in err_msg or "users.email" in err_msg:
            return jsonify({"success": False, "message": "Email is already registered."}), 409
        return jsonify({"success": False, "message": "Account registration collision."}), 409

    return jsonify({"success": True, "user": user}), 201


@app.route("/api/auth/login", methods=["POST"])
def auth_login_api():
    """Authenticate user with anti-enumeration, dual rate limiting, and session rotation."""
    # 1. Strict Origin verification
    if not validate_strict_origin(request):
        return jsonify({"success": False, "message": "Forbidden: Invalid origin."}), 403

    # 2. Pre-auth CSRF verification
    if not verify_pre_auth_csrf(request):
        return jsonify({"success": False, "message": "Forbidden: Invalid or missing CSRF token."}), 403

    # 3. Input parsing
    data = request.get_json(silent=True) or {}
    username_or_email = str(data.get("username") or data.get("email") or "").strip()
    password = str(data.get("password") or "")

    client_ip = get_client_ip(request)
    ip_hash = hashlib.sha256(client_ip.encode("utf-8")).hexdigest()
    user_hash = hashlib.sha256(username_or_email.lower().encode("utf-8")).hexdigest()

    # 4. Concurrency-safe dual rate limiting reservation
    allowed, res_id, retry_after = database.reserve_login_attempt(
        ip_hash=ip_hash,
        user_hash=user_hash,
        ip_max=getattr(config, "AUTH_MAX_LOGIN_ATTEMPTS_PER_IP", 20),
        pair_max=getattr(config, "AUTH_MAX_LOGIN_ATTEMPTS_PER_USER_IP", 5),
        window_seconds=getattr(config, "AUTH_LOGIN_WINDOW_SECONDS", 900)
    )
    if not allowed:
        resp = jsonify({"success": False, "message": "Too many failed login attempts. Please try again later."})
        if retry_after:
            resp.headers["Retry-After"] = str(retry_after)
        return resp, 429

    # 5. Authentication with universal anti-enumeration
    user = authenticate_user(username_or_email, password)
    if not user:
        if res_id:
            database.confirm_login_failure(res_id)
        return jsonify({"success": False, "message": "Invalid username or password."}), 401

    # 6. Release reservation on success (releases only this request's reservation)
    if res_id:
        database.release_login_reservation(res_id)

    # 7. Session creation / rotation
    cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
    existing_raw_token = request.cookies.get(cookie_name)
    user_agent = request.headers.get("User-Agent")

    if existing_raw_token:
        try:
            raw_token, csrf_token = rotate_session(
                existing_raw_token,
                authenticating_user_id=user["id"],
                client_ip=client_ip,
                user_agent=user_agent
            )
        except Exception:
            # If rotation fails (e.g. invalid or cross-user old token), establish fresh session
            raw_token = create_session_for_user(user["id"], client_ip, user_agent)
            token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            csrf_token = generate_post_auth_csrf(token_hash)
    else:
        raw_token = create_session_for_user(user["id"], client_ip, user_agent)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        csrf_token = generate_post_auth_csrf(token_hash)

    resp = jsonify({
        "success": True,
        "csrf_token": csrf_token,
        "user": {
            "id": user["id"],
            "username": user["username"],
            "email": user["email"],
            "role": user["role"]
        }
    })
    resp.set_cookie(
        cookie_name,
        raw_token,
        httponly=getattr(config, "SESSION_COOKIE_HTTPONLY", True),
        samesite=getattr(config, "SESSION_COOKIE_SAMESITE", "Lax"),
        secure=getattr(config, "SESSION_COOKIE_SECURE", False),
        max_age=43200,
        path="/"
    )
    resp.delete_cookie("pre_csrf")
    return resp, 200


@app.route("/api/auth/logout", methods=["POST"])
def auth_logout_api():
    """Revoke current device session with Origin and CSRF verification."""
    # 1. Strict Origin verification
    if not validate_strict_origin(request):
        return jsonify({"success": False, "message": "Forbidden: Invalid origin."}), 403

    cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
    raw_token = request.cookies.get(cookie_name)
    if not raw_token:
        return jsonify({"success": False, "message": "Authentication required."}), 401

    session_info = validate_session_token(raw_token)
    if not session_info:
        resp = jsonify({"success": False, "message": "Session invalid or expired."})
        resp.delete_cookie(cookie_name)
        return resp, 401

    # 2. Post-auth CSRF verification
    if not verify_post_auth_csrf(request, session_info["token_hash"]):
        return jsonify({"success": False, "message": "Forbidden: Invalid or missing CSRF token."}), 403

    revoke_current_session(raw_token)
    resp = jsonify({"success": True, "message": "Logged out successfully."})
    resp.delete_cookie(cookie_name)
    return resp, 200


@app.route("/api/auth/logout_all", methods=["POST"])
def auth_logout_all_api():
    """Revoke all sessions for current user across all devices."""
    # 1. Strict Origin verification
    if not validate_strict_origin(request):
        return jsonify({"success": False, "message": "Forbidden: Invalid origin."}), 403

    cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
    raw_token = request.cookies.get(cookie_name)
    if not raw_token:
        return jsonify({"success": False, "message": "Authentication required."}), 401

    session_info = validate_session_token(raw_token)
    if not session_info:
        resp = jsonify({"success": False, "message": "Session invalid or expired."})
        resp.delete_cookie(cookie_name)
        return resp, 401

    # 2. Post-auth CSRF verification
    if not verify_post_auth_csrf(request, session_info["token_hash"]):
        return jsonify({"success": False, "message": "Forbidden: Invalid or missing CSRF token."}), 403

    revoke_all_sessions(session_info["user_id"])
    resp = jsonify({"success": True, "message": "All sessions revoked."})
    resp.delete_cookie(cookie_name)
    return resp, 200


@app.route("/api/auth/me", methods=["GET"])
@require_user_auth
def auth_me_api():
    """Inspect current authenticated user session and restore session-bound CSRF token."""
    token_hash = g.current_user.get("token_hash", "")
    csrf_token = generate_post_auth_csrf(token_hash) if token_hash else ""
    return jsonify({
        "success": True,
        "user": g.current_user,
        "csrf_token": csrf_token,
    }), 200


# =====================================================
# FRONTEND PAGES (SPA)
# =====================================================

@app.route("/")
@app.route("/prices")
@app.route("/arbitrage")
@app.route("/trades")
@app.route("/spread-logs")
@app.route("/settings")
def index_page():
    return render_template("index.html", allow_registration=bool(getattr(config, "ALLOW_REGISTRATION", False)))


@app.route("/favicon.ico")
def favicon_ico():
    return app.send_static_file("arbipulse-logo.png")


# =====================================================
# CORE DEX MARKET & LIQUIDITY API
# =====================================================

@app.route("/api/market", methods=["GET"])
@require_user_auth
def market_api():
    try:
        uid = g.user_id
        user_settings = load_all_bot_settings(user_id=uid)

        client_addr = (request.args.get("address") or user_settings.get("wallet_address") or "").strip()
        client_chain_id = request.args.get("chain_id")
        target_cid = None
        if client_chain_id:
            try:
                cid = int(client_chain_id)
                if cid in config.CHAIN_REGISTRY:
                    target_cid = cid
                    save_bot_setting("chain_id", cid, user_id=uid)
            except (ValueError, TypeError):
                pass
        if not target_cid:
            target_cid = int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))

        if client_addr and client_addr.startswith("0x") and len(client_addr) == 42:
            if user_settings.get("wallet_address") != client_addr:
                save_bot_setting("wallet_address", client_addr, user_id=uid)

        custom_amount = request.args.get("amount") or request.args.get("trade_amount")
        parsed_amount = None
        if custom_amount:
            try:
                parsed_amount = float(custom_amount)
            except (ValueError, TypeError):
                parsed_amount = None

        req_symbol = request.args.get("symbol")
        req_buy_dex = str(request.args.get("buy_dex") or "").strip()
        req_sell_dex = str(request.args.get("sell_dex") or "").strip()
        pair_sel = _resolve_pair_selection(target_cid, user_settings, requested_symbol=req_symbol)
        market = analyze_market(
            custom_amount=parsed_amount,
            chain_id=target_cid,
            user_id=uid,
            symbol=pair_sel["analyze_symbol"],
            trading_mode=user_settings.get("trading_mode"),
            scan_all_pairs=pair_sel["scan_all_pairs"],
        )
        if pair_sel["pair_mode"] == "manual":
            pref_buy = req_buy_dex or (
                str(user_settings.get("preferred_buy_dex") or "")
                if (not req_symbol or str(user_settings.get("symbol") or "").strip() == pair_sel["active_symbol"])
                else ""
            )
            pref_sell = req_sell_dex or (
                str(user_settings.get("preferred_sell_dex") or "")
                if (not req_symbol or str(user_settings.get("symbol") or "").strip() == pair_sel["active_symbol"])
                else ""
            )
            _apply_preferred_route(
                market,
                buy_dex=pref_buy,
                sell_dex=pref_sell,
                symbol=pair_sel["active_symbol"],
                user_settings=user_settings,
                chain_id=target_cid,
            )
        if isinstance(market, dict):
            mkt_has_v3 = len(config.CHAIN_REGISTRY.get(target_cid, {}).get("v3_protocols") or {}) >= 2
            if config.get_low_fee_v3_only(user_settings) and mkt_has_v3:
                cur_best = market.get("best_route") if isinstance(market.get("best_route"), dict) else None
                v3_opps = [
                    o for o in (market.get("opportunities") or [])
                    if isinstance(o, dict)
                    and not o.get("no_v3_route")
                    and not config.is_v2_dex_name(o.get("buy_dex"), o, chain_id=target_cid)
                    and not config.is_v2_dex_name(o.get("sell_dex"), o, chain_id=target_cid)
                ]
                if v3_opps and cur_best and (
                    config.is_v2_dex_name(cur_best.get("buy_dex"), cur_best, chain_id=target_cid)
                    or config.is_v2_dex_name(cur_best.get("sell_dex"), cur_best, chain_id=target_cid)
                ):
                    picked_v3 = v3_opps[0]
                    market["best_route"] = picked_v3
                    market["buy_dex"] = picked_v3.get("buy_dex", "")
                    market["sell_dex"] = picked_v3.get("sell_dex", "")
                    market["spread_pct"] = picked_v3.get("spread_pct", market.get("spread_pct", 0.0))
                    market["net_profit"] = picked_v3.get("net_profit_usdt", market.get("net_profit", 0.0))
                if v3_opps:
                    market["top_opportunities"] = v3_opps[:10]
        if not market:
            return jsonify({
                "success": False,
                "message": "Unable to fetch on-chain DEX reserves. Check RPC node status."
            }), 503

        market["timestamp"] = time.time() * 1000

        # Calculate live wallet equity
        prices = market.get("prices", {})
        avg_eth_price = float(
            market.get("eth_price_usdt")
            or (market.get("best_route") or {}).get("eth_price_usdt")
            or (sum(prices.values()) / len(prices) if prices else 3000.0)
        )
        wallet = get_wallet_balances(avg_eth_price, wallet_address=client_addr or None, chain_id=target_cid, user_id=uid)

        # Gating rules:
        # If wallet is disconnected/zero balance or Emergency Stop is active, show 0 trades and 0 profit.
        # Keep Simulation data completely separate from LIVE.
        is_wallet_connected = bool(wallet.get("is_connected")) and bool(wallet.get("wallet_address"))
        total_balance = float(wallet.get("total_equity_usdt", 0.0))
        global_mode = str(getattr(config, "TRADING_MODE", "MOCK")).upper()
        user_mode = str(user_settings.get("trading_mode", "MOCK")).upper()
        mode = user_mode if user_mode in ("MOCK", "TESTNET", "LIVE") else global_mode
        is_emergency = is_effective_emergency_stop(user_settings, mode=mode)

        pnl_stats = get_live_pnl_summary(mode=mode if mode == "LIVE" else None, user_id=uid)
        if not is_wallet_connected or total_balance <= 0.0 or is_emergency:
            display_profit = 0.0
            display_trades = 0
            display_roi = 0.0
            display_win_rate = 0.0
        else:
            display_profit = float(pnl_stats.get("total_net_profit", 0.0))
            display_trades = int(pnl_stats.get("total_trades", 0))
            display_roi = float(pnl_stats.get("roi", 0.0))
            display_win_rate = float(pnl_stats.get("win_rate", 0.0))

        latest_trade = get_latest_trade(mode=mode if mode == "LIVE" else None, user_id=uid)

        # Truthfully evaluate engine status for selected chain & live market conditions
        active_cid = target_cid or int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
        base_engine_status = get_engine_status(active_cid, user_id=uid)

        if (
            bool(user_settings.get("auto_trade", user_settings.get("auto_trade_enabled", False)))
            and not is_emergency
            and not base_engine_status.startswith("STANDBY -")
            and not base_engine_status.startswith("BLOCKED")
        ):
            best = market.get("best_route") if market else None
            existing_detail = dict(user_auto_trader_details.get(uid) or {})
            if existing_detail.get("status_code") in ("EXECUTING", "FILLED", "INSUFFICIENT_WALLET_BALANCE", "PENDING_SIGNATURE"):
                current_exec_status = existing_detail.get("execution_status") or base_engine_status
            elif best:
                net_p = float(best.get("net_profit_usdt", 0.0))
                amt_for_min = float(best.get("amount_in") or parsed_amount or user_settings.get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0)))
                min_net_req = compute_required_net_profit_usdt(
                    amt_for_min,
                    user_settings=user_settings,
                    trading_mode=mode,
                )
                if net_p <= 0 or net_p < min_net_req:
                    _mkt_quote_sym = _resolve_active_quote_token(
                        best.get("token_pair") or (market.get("symbol") if market else None) or user_settings.get("symbol")
                    )
                    current_exec_status = (
                        f"STANDBY: Unprofitable spread (Net: -${abs(net_p):.4f} {_mkt_quote_sym})"
                        if net_p <= 0
                        else f"STANDBY: Net profit (${net_p:.4f}) below minimum (${min_net_req:.4f} {_mkt_quote_sym})"
                    )
                    _set_auto_trader_status(
                        uid,
                        current_exec_status,
                        "BELOW_MIN_PROFIT_THRESHOLD",
                        f"Net ${net_p:+.4f} < Min ${min_net_req:.4f} {_mkt_quote_sym}",
                        best_net_profit_usdt=net_p,
                        min_profit_threshold=min_net_req,
                    )
                elif not best.get("is_gas_acceptable", True):
                    current_exec_status = "STANDBY: Gas price exceeds ceiling"
                elif best.get("max_price_impact_pct", 0) > config.MAX_PRICE_IMPACT_PCT:
                    current_exec_status = f"STANDBY: Price impact ({best.get('max_price_impact_pct'):.2f}%) exceeds safety limit"
                else:
                    current_exec_status = base_engine_status
            else:
                current_exec_status = base_engine_status
        else:
            current_exec_status = base_engine_status

        user_execution_statuses[uid] = current_exec_status
        auto_status_payload = build_user_auto_trader_status(uid, chain_id=active_cid)
        user_logs = user_execution_audit_logs.get(uid, [])
        last_trade_res = get_user_last_trade_result(uid)

        now_iso = utc_now_iso()
        now_ms = utc_now_ms()
        effective_sym = (market.get("best_route") or {}).get("token_pair") or market.get("token_pair") or pair_sel["active_symbol"]
        if pair_sel["pair_mode"] == "auto" and effective_sym and str(user_settings.get("symbol") or "").strip() != effective_sym:
            save_bot_setting("symbol", effective_sym, user_id=uid)
        chain_info_resp = config.CHAIN_REGISTRY.get(target_cid, {})
        chain_dexes = list(chain_info_resp.get("dexes") or config.SUPPORTED_DEXES)
        reserves_map = market.get("reserves") or {}
        dex_prices_map = market.get("dex_prices") or {}
        if not dex_prices_map or len(dex_prices_map) < len(chain_dexes):
            from arbitrage import enrich_dex_prices_for_chain
            dex_prices_map = enrich_dex_prices_for_chain(
                chain_id=target_cid,
                active_symbol=effective_sym,
                prices=prices,
                reserves=reserves_map,
                alt_fetch_amount=float(parsed_amount or user_settings.get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0))),
                trading_mode=user_settings.get("trading_mode"),
            )
        wallet_dex_list = list(dict.fromkeys(chain_dexes + list(dex_prices_map.keys()) + list(prices.keys())))
        return jsonify({
            "success": True,
            "arbitrage_available": bool(market.get("arbitrage_available", True)),
            "scan_ms": float(market.get("scan_ms", 0.0)),
            "mc3_ms": float(market.get("mc3_ms", market.get("scan_ms", 0.0))),
            "multicall3_used": bool(market.get("multicall3_used", False)),
            "timestamp": now_ms,
            "server_time_utc": now_iso,
            "server_timestamp_ms": now_ms,
            "symbol": effective_sym,
            "base_symbol": (effective_sym.split("/")[0].strip().upper() if "/" in str(effective_sym) else "WETH"),
            "quote_symbol": _resolve_active_quote_token(effective_sym),
            "configured_symbol": pair_sel["active_symbol"],
            "pair_mode": pair_sel["pair_mode"],
            "supported_pairs": pair_sel["supported_pairs"],
            "dexes": list(dex_prices_map.keys()) or chain_dexes,
            "dex_prices": dex_prices_map,
            "data": market,
            "optimal_trade_amount": float((market.get("best_route") or {}).get("optimal_trade_amount") or market.get("optimal_trade_amount") or 0.0),
            "recommended_amount_usdt": float((market.get("best_route") or {}).get("recommended_amount_usdt") or market.get("recommended_amount_usdt") or 0.0),
            "top_opportunities": market.get("top_opportunities") or (market.get("opportunities") or [])[:10],
            "triangular_opportunities": market.get("triangular_opportunities") or [],
            "wallet": wallet,
            "summary": {
                "balance": total_balance,
                "total_profit": display_profit,
                "total_trades": display_trades,
                "roi": display_roi,
                "win_rate": display_win_rate,
                "total_gas_spent": float(pnl_stats.get("total_gas_spent", 0.0)),
                "avg_profit": float(pnl_stats.get("avg_profit_per_trade", 0.0)),
                "treasury_buckets": pnl_stats.get("treasury_buckets", {}),
                "is_wallet_connected": is_wallet_connected,
                "emergency_stop": is_emergency,
                "trading_mode": mode,
                "eth_price_usdt": round(avg_eth_price, 2),
                "wallet_status": {
                    dex: {
                        "connected": bool(dex in prices or (dex_prices_map.get(dex) or {}).get("status") in ("ACTIVE", "ALT_PAIR")),
                        "status": (dex_prices_map.get(dex) or {}).get("status", "ACTIVE" if dex in prices else "NO_POOL"),
                        "source": (dex_prices_map.get(dex) or reserves_map.get(dex) or {}).get("source", "rpc"),
                    }
                    for dex in wallet_dex_list
                }
            },
            "settings": current_settings(user_id=uid),
            "latest_trade": latest_trade,
            "execution_status": current_exec_status,
            "auto_trade_status": auto_status_payload,
            "last_execution_result": last_trade_res,
            "last_skip_reason": (
                last_trade_res.get("skip_reason", "")
                if isinstance(last_trade_res, dict) else ""
            ),
            "execution_logs": user_logs[:15],
        })
    except Exception as exc:
        return jsonify({"success": False, "message": f"Server error: {str(exc)}"}), 500


@app.route("/api/execution-logs", methods=["GET"])
@require_user_auth
def execution_logs_api():
    """Return rolling execution diagnostics and skip events strictly for the authenticated user."""
    uid = g.user_id
    user_settings = load_all_bot_settings(user_id=uid)
    cid_param = request.args.get("chain_id")
    target_cid = None
    if cid_param:
        try:
            target_cid = int(cid_param)
        except (ValueError, TypeError):
            pass
    active_cid = target_cid or int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
    logs = user_execution_audit_logs.get(uid, [])
    return jsonify({
        "success": True,
        "logs": logs,
        "total": len(logs),
        "execution_status": get_user_execution_status(uid, chain_id=active_cid),
        "server_time_utc": utc_now_iso(),
        "server_timestamp_ms": utc_now_ms(),
    })


@app.route("/api/trade/verify-profit", methods=["POST"])
@require_user_auth
def verify_profit_api():
    """Real-time pre-execution profitability check.

    Fetches a FRESH DEX quote, recalculates gross profit, gas cost (ETH price × gas units × gas gwei),
    slippage cost, and net profit. Returns is_profitable=True only if netProfit > 0 after ALL costs.
    Called by the frontend auto-execute engine immediately before MetaMask signing — never uses stale data.
    """
    try:
        uid = g.user_id
        user_settings = load_all_bot_settings(user_id=uid)
        req_data = request.get_json(force=True, silent=True) or {}
        req_sym_vp = str(req_data.get("pair") or req_data.get("symbol") or "").strip()
        if req_sym_vp.upper() == "AUTO":
            req_sym_vp = ""
        req_amt_vp = req_data.get("amount_usdt") if req_data.get("amount_usdt") is not None else req_data.get("trade_amount")
        trade_amount = float(req_amt_vp or user_settings.get("trade_amount") or config.DEFAULT_TRADE_AMOUNT)
        req_slip_vp = req_data.get("slippage_pct")
        try:
            eff_slippage_vp = float(req_slip_vp) if req_slip_vp is not None else float(user_settings.get("slippage_pct", getattr(config, "SLIPPAGE_PCT", 0.5)))
        except (TypeError, ValueError):
            eff_slippage_vp = float(user_settings.get("slippage_pct", getattr(config, "SLIPPAGE_PCT", 0.5)))
        force_exec_vp = (req_data.get("force_execute") is True) or (str(req_data.get("force_execute", "")).strip().lower() in ("1", "true", "yes", "on"))
        chain_id_param = req_data.get("chain_id")

        # Resolve per-request chain without mutating global config state
        active_chain_id = int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
        if chain_id_param is not None:
            try:
                cid = int(chain_id_param)
                if cid in config.CHAIN_REGISTRY:
                    active_chain_id = cid
            except (ValueError, TypeError):
                pass

        chain_info = config.CHAIN_REGISTRY.get(active_chain_id, {})

        # Phase 8 Router Uniqueness Guard
        is_routers_valid, router_reason, _ = config.validate_chain_dex_routers(active_chain_id)
        if not is_routers_valid:
            return jsonify({
                "is_profitable": False,
                "arbitrage_available": False,
                "net_profit_usdt": 0.0,
                "skip_reason": router_reason,
                "message": router_reason,
            })

        req_sym_vp = str(req_data.get("symbol") or "").strip()
        if req_sym_vp.upper() == "AUTO":
            req_sym_vp = ""
        pair_sel_vp = _resolve_pair_selection(active_chain_id, user_settings, requested_symbol=req_sym_vp or None)
        symbol_str = str(req_sym_vp or pair_sel_vp["active_symbol"] or getattr(config, "SYMBOL", "WETH/USDT"))
        parts = symbol_str.split("/")
        base_sym = parts[0] if len(parts) > 0 else "WETH"
        quote_sym = parts[1] if len(parts) > 1 else "USDT"

        # Fresh quote from all DEXes
        from dex_engine import get_all_dex_quotes, estimate_arbitrage_gas_cost_usd, is_v3_execution_ready
        from arbitrage import _calculate_net_profit, _resolve_eth_ref_price, is_spread_capped_pair, get_max_realistic_spread_pct

        vp_mode = str(user_settings.get("trading_mode", getattr(config, "TRADING_MODE", "MOCK"))).upper()
        try:
            quotes = get_all_dex_quotes(trade_amount, base_sym, quote_sym, chain_id=active_chain_id, trading_mode=vp_mode)
        except Exception as exc:
            return jsonify({
                "is_profitable": False,
                "net_profit_usdt": 0.0,
                "skip_reason": f"INSUFFICIENT_PROFIT: Failed to fetch fresh quote: {exc}",
            })

        if len(quotes) < 2:
            fail_reason = router_reason if not is_routers_valid else "No executable DEX route found. Please check network connection or liquidity pools."
            return jsonify({
                "is_profitable": False,
                "arbitrage_available": False,
                "net_profit_usdt": 0.0,
                "skip_reason": fail_reason,
                "message": fail_reason,
            })

        # Find the best buy/sell pair (or requested DEX route if specified)
        best_net = None
        best_result = None
        best_buy_dex = None
        best_sell_dex = None

        avg_eth_price = (
            sum(q["spot_price"] for q in quotes.values()) / len(quotes)
            if base_sym.upper() in ("WETH", "ETH")
            else float(_resolve_eth_ref_price(active_chain_id, base_sym=base_sym))
        )
        gas_info = estimate_arbitrage_gas_cost_usd(avg_eth_price, chain_id=active_chain_id)
        gas_gwei = gas_info["gas_price_gwei"]

        req_buy_dex = str(req_data.get("buy_dex") or (user_settings.get("preferred_buy_dex") if pair_sel_vp["pair_mode"] == "manual" else "") or "").strip()
        req_sell_dex = str(req_data.get("sell_dex") or (user_settings.get("preferred_sell_dex") if pair_sel_vp["pair_mode"] == "manual" else "") or "").strip()

        def _is_v3_quote_only(dex_n: str) -> bool:
            return bool(
                vp_mode in ("LIVE", "TESTNET")
                and config.is_v3_dex(dex_n, chain_id=active_chain_id)
                and not is_v3_execution_ready(dex_n, chain_id=active_chain_id, user_settings=user_settings)
            )

        if req_buy_dex and req_sell_dex and (_is_v3_quote_only(req_buy_dex) or _is_v3_quote_only(req_sell_dex)):
            return jsonify({
                "is_profitable": False,
                "execution_status": "QUOTE_ONLY",
                "net_profit_usdt": 0.0,
                "skip_reason": f"QUOTE_ONLY: {req_buy_dex}/{req_sell_dex} requires a configured V3-enabled DexArbitrage contract or V3ToV2RouterAdapter on chain {active_chain_id}.",
            })

        max_spread_cap = get_max_realistic_spread_pct(mode=vp_mode)
        check_unrealistic = bool(is_spread_capped_pair(symbol_str))
        unrealistic_skip_reason = ""

        for buy_dex, buy_q in quotes.items():
            for sell_dex, sell_q in quotes.items():
                if buy_dex == sell_dex:
                    continue
                if req_buy_dex and req_sell_dex and (buy_dex != req_buy_dex or sell_dex != req_sell_dex):
                    continue
                if _is_v3_quote_only(buy_dex) or _is_v3_quote_only(sell_dex):
                    continue
                if sell_q["spot_price"] <= buy_q["spot_price"]:
                    continue
                pair_spread_pct = ((sell_q["spot_price"] - buy_q["spot_price"]) / buy_q["spot_price"]) * 100.0 if buy_q["spot_price"] > 0 else 0.0
                if check_unrealistic and pair_spread_pct > max_spread_cap:
                    unrealistic_skip_reason = f"UNREALISTIC_SPREAD_GUARD: Spread {pair_spread_pct:.2f}% exceeds {max_spread_cap:.1f}% max cap on {symbol_str}."
                    continue
                result = _calculate_net_profit(
                    trade_amt=trade_amount,
                    buy_q=buy_q,
                    sell_q=sell_q,
                    gas_price_gwei=gas_gwei,
                    eth_price_usdt=avg_eth_price,
                    chain_id=active_chain_id,
                    trading_mode=vp_mode,
                    gas_cost_override_usd=gas_info.get("l2_gas_cost_usd", gas_info.get("gas_cost_usd")),
                    slippage_pct=eff_slippage_vp,
                    user_settings=user_settings,
                )
                net = result.get("net_profit_usdt", -999.0)
                if best_net is None or net > best_net:
                    best_net = net
                    best_result = result
                    best_buy_dex = buy_dex
                    best_sell_dex = sell_dex

        if not force_exec_vp and (best_result is None or best_net is None or best_net <= 0):
            reason = (
                unrealistic_skip_reason
                or (best_result or {}).get("skip_reason")
                or "INSUFFICIENT_PROFIT: No profitable route after gas + slippage"
            )
            return jsonify({
                "is_profitable": False,
                "route": f"{symbol_str} • {best_buy_dex or req_buy_dex} -> {best_sell_dex or req_sell_dex}",
                "buy_dex": best_buy_dex or req_buy_dex,
                "sell_dex": best_sell_dex or req_sell_dex,
                "trade_amount": trade_amount,
                "gross_return_usdt": float((best_result or {}).get("usdt_out", 0.0)),
                "net_profit_usdt": float(best_net or 0),
                "skip_reason": reason,
                "gross_profit_usdt": float((best_result or {}).get("gross_profit_usdt", 0)),
                "gas_cost_usdt": float((best_result or {}).get("gas_cost_usdt", 0)),
                "slippage_cost_usdt": float((best_result or {}).get("slippage_cost_usdt", 0)),
                "slippage_buffer_usdt": float((best_result or {}).get("slippage_buffer_usdt", 0)),
                "slippage_pct": float((best_result or {}).get("slippage_pct", eff_slippage_vp)),
            })
        if best_result is None:
            return jsonify({
                "is_profitable": False,
                "net_profit_usdt": 0.0,
                "skip_reason": unrealistic_skip_reason or "INSUFFICIENT_PROFIT: Selected DEX route has no spread or liquidity.",
            })

        return jsonify({
            "is_profitable": bool((best_net or 0) > 0 or force_exec_vp),
            "force_execute": force_exec_vp,
            "symbol": symbol_str,
            "quote_symbol": quote_sym,
            "funding_token": quote_sym,
            "route": f"{symbol_str} • {best_buy_dex} -> {best_sell_dex}",
            "buy_dex": best_buy_dex,
            "sell_dex": best_sell_dex,
            "chain_id": active_chain_id,
            "chain_name": chain_info.get("name", ""),
            "trade_amount": trade_amount,
            "net_profit_usdt": float(best_net),
            "required_net_profit_usdt": float(best_result.get("required_net_profit_usdt") or compute_required_net_profit_usdt(trade_amount, user_settings=user_settings, trading_mode=vp_mode)),
            "net_profit_pct": float(best_result.get("net_profit_pct", 0)),
            "gross_return_usdt": float(best_result.get("usdt_out", 0)),
            "gross_profit_usdt": float(best_result.get("gross_profit_usdt", 0)),
            "gas_cost_usdt": float(best_result.get("gas_cost_usdt", 0)),
            "slippage_cost_usdt": float(best_result.get("slippage_cost_usdt", 0)),
            "slippage_buffer_usdt": float(best_result.get("slippage_buffer_usdt", 0)),
            "slippage_pct": float(best_result.get("slippage_pct", eff_slippage_vp)),
            "dex_fees_usdt": float(best_result.get("dex_fees_usdt", 0)),
            "dex_fee_pct": float(best_result.get("dex_fee_pct", 0.30)),
            "dex_fee_fraction": float(best_result.get("dex_fee_fraction", 0.003)),
            "dex_fee_leg1_usdt": float(best_result.get("dex_fee_leg1_usdt", 0)),
            "dex_fee_leg2_usdt": float(best_result.get("dex_fee_leg2_usdt", 0)),
            "weth_out": float(best_result.get("weth_out", 0)),
            "usdt_out": float(best_result.get("usdt_out", 0)),
            "min_usdt_out": float(best_result.get("min_usdt_out", 0)),
            "buy_price": float(quotes[best_buy_dex]["spot_price"]),
            "sell_price": float(quotes[best_sell_dex]["spot_price"]),
            "max_price_impact_pct": float(best_result.get("max_price_impact_pct", 0)),
            "gas_price_gwei": float(gas_gwei),
            "verified_at": __import__("time").time(),
            "skip_reason": "",
        })

    except Exception as exc:
        return jsonify({
            "is_profitable": False,
            "net_profit_usdt": 0.0,
            "skip_reason": f"Server error during profit check: {str(exc)}",
        }), 500



# ============================================================
# TREASURY & PROFIT WITHDRAWAL API
# ============================================================

def get_explorer_tx_url(chain_id: int, tx_hash: str) -> str:
    """Return truthful block explorer URL for a given EVM transaction hash."""
    if not tx_hash or not str(tx_hash).startswith("0x") or len(str(tx_hash)) != 66:
        return ""
    explorers = {
        42161: "https://arbiscan.io/tx/",
        421614: "https://sepolia.arbiscan.io/tx/",
        8453: "https://basescan.org/tx/",
        84532: "https://sepolia.basescan.org/tx/",
        1: "https://etherscan.io/tx/",
        11155111: "https://sepolia.etherscan.io/tx/",
    }
    base = explorers.get(int(chain_id))
    if not base:
        chain_data = config.CHAIN_REGISTRY.get(int(chain_id), {})
        base_exp = chain_data.get("explorer", "").rstrip("/")
        if base_exp:
            base = f"{base_exp}/tx/"
    return f"{base}{tx_hash}" if base else ""


def get_contract_owner(chain_id: int, contract_address: str) -> Optional[str]:
    """Query DexArbitrage contract.owner() view function via RPC."""
    if not contract_address or not str(contract_address).startswith("0x") or len(str(contract_address)) != 42:
        return None
    try:
        from web3 import Web3
        from treasury_execution import DEX_ARBITRAGE_ABI
        chain_info = config.CHAIN_REGISTRY.get(chain_id, {})
        rpc_url = chain_info.get("rpc_url") or getattr(config, "RPC_URL", "")
        if not rpc_url:
            return None
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        if not w3.is_connected():
            return None
        contract = w3.eth.contract(
            address=Web3.to_checksum_address(contract_address),
            abi=DEX_ARBITRAGE_ABI
        )
        return contract.functions.owner().call()
    except Exception:
        return None


@app.route("/api/treasury/status", methods=["GET"])
@require_user_auth
def treasury_status_api():
    """Retrieve treasury metrics: total profit, withdrawn amount, withdrawable balance, and recent history strictly for authenticated user."""
    try:
        uid = g.user_id
        user_settings = load_all_bot_settings(user_id=uid)
        mode = request.args.get("mode") or user_settings.get("trading_mode", "LIVE")
        active_cid = int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 11155111)))
        chain_info = config.CHAIN_REGISTRY.get(active_cid, {})
        contract_addr = resolve_user_contract_address(user_settings, active_cid)

        total_profit = get_total_profit(mode=mode, user_id=uid)
        total_withdrawn = get_total_withdrawn(mode=mode, user_id=uid)
        withdrawable = get_withdrawable_profit(mode=mode, user_id=uid)

        profit_source = "database"
        on_chain_bal = 0.0
        if mode != "MOCK":
            rpc_url = user_settings.get("rpc_url", chain_info.get("rpc_url", getattr(config, "RPC_URL", "")))
            if contract_addr and rpc_url:
                try:
                    from treasury_execution import check_contract_balance
                    from web3 import Web3
                    w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
                    sym = user_settings.get("symbol", getattr(config, "SYMBOL", "WETH/USDC"))
                    quote_sym = sym.split("/")[1] if "/" in sym else "USDC"
                    tokens_map = chain_info.get("tokens", {})
                    token_info = tokens_map.get(quote_sym, {})
                    token_addr = token_info.get("address", "")
                    decimals = int(token_info.get("decimals", 6 if quote_sym in ("USDC", "USDT") else 18))
                    if w3.is_connected() and token_addr:
                        on_chain_bal = round(float(check_contract_balance(w3, contract_addr, token_addr, decimals)), 4)
                        if on_chain_bal > 0:
                            profit_source = "contract_on_chain"
                except Exception:
                    pass

        withdrawals = get_treasury_withdrawals(limit=25, mode=mode, user_id=uid)
        for w in withdrawals:
            w["explorer_tx_url"] = get_explorer_tx_url(w.get("chain_id", active_cid), w.get("tx_hash", ""))
        buckets = get_treasury_buckets_summary(mode=mode, user_id=uid)
        allocations = get_treasury_allocations(limit=15, mode=mode, user_id=uid)

        contract_owner = None
        if contract_addr:
            contract_owner = get_contract_owner(active_cid, contract_addr)

        user_wallet = user_settings.get("wallet_address", "")
        withdrawable_destination = ""
        if mode == "LIVE":
            withdrawable_destination = contract_owner or user_wallet
        else:
            withdrawable_destination = user_wallet or "0xSIMULATED_WALLET"

        treasury_recipient = user_wallet or getattr(config, "TREASURY_ADDRESS", "")
        resp_contract_addr = contract_addr

        return jsonify({
            "success": True,
            "chain_id": active_cid,
            "chain_name": chain_info.get("name", "sepolia"),
            "contract_address": resp_contract_addr,
            "total_profit_usdt": total_profit,
            "total_withdrawn_usdt": total_withdrawn,
            "withdrawable_profit_usdt": withdrawable,
            "withdrawable_profit_source": profit_source,
            "profit_source": profit_source,
            "withdrawable_destination": withdrawable_destination,
            "on_chain_balance": on_chain_bal,
            "buckets_label": "Accounting allocation (not on-chain balances)",
            "treasury_address": treasury_recipient,
            "trading_mode": mode,
            "recent_withdrawals": withdrawals,
            "buckets": buckets,
            "recent_allocations": allocations,
        })
    except Exception as exc:
        return jsonify({"success": False, "message": f"Treasury error: {str(exc)}"}), 500


@app.route("/api/treasury/withdraw", methods=["POST"])
@require_user_auth
def treasury_withdraw_api():
    """Execute or record a truthful profit withdrawal strictly scoped to authenticated user."""
    try:
        uid = g.user_id
        user_settings = load_all_bot_settings(user_id=uid)

        data = request.get_json(force=True, silent=True) or {}
        try:
            amount = float(data.get("amount", 0.0))
        except (ValueError, TypeError):
            return jsonify({"success": False, "status": "INVALID_AMOUNT", "message": "Withdrawal amount must be a valid number greater than 0."}), 400

        token = (data.get("token") or "USDT").upper().strip()
        recipient = (data.get("recipient_address") or data.get("wallet_address") or "").strip()
        client_tx_hash = (data.get("tx_hash") or "").strip()
        try:
            chain_id_val = int(data.get("chain_id") or user_settings.get("chain_id", getattr(config, "CHAIN_ID", 11155111)))
        except (ValueError, TypeError):
            return jsonify({"success": False, "status": "INVALID_CHAIN_ID", "message": "Withdrawal chain_id must be a valid integer."}), 400
        chain_info = config.CHAIN_REGISTRY.get(chain_id_val, {})
        
        # Check trading mode / simulation flag
        req_mode = str(data.get("mode", "")).upper().strip()
        is_simulation = bool(data.get("simulation", False)) or (req_mode == "MOCK")
        mode = "MOCK" if is_simulation else (req_mode or str(user_settings.get("trading_mode", "LIVE")))

        # In LIVE mode, DexArbitrage.withdrawToken pays only the contract owner
        contract_check_addr = (
            user_settings.get("contract_address")
            or getattr(config, "TREASURY_CONTRACT_ADDRESS", "")
            or getattr(config, "ARBITRAGE_CONTRACT_ADDRESS", "")
        ).strip()

        if mode == "LIVE" and contract_check_addr:
            owner = get_contract_owner(chain_id_val, contract_check_addr)
            if owner:
                if not recipient:
                    recipient = owner
                elif recipient.strip().lower() != owner.strip().lower():
                    return jsonify({
                        "success": False,
                        "status": "RECIPIENT_NOT_OWNER",
                        "message": f"Funds can only go to the owner wallet ({owner})."
                    }), 400

        if not recipient:
            recipient = str(user_settings.get("wallet_address", "")).strip()

        # 1. Validate Amount
        if amount <= 0.0:
            return jsonify({"success": False, "status": "INVALID_AMOUNT", "message": "Withdrawal amount must be greater than 0."}), 400

        # 2. Validate Recipient Address
        if not recipient or not recipient.startswith("0x") or len(recipient) != 42:
            return jsonify({"success": False, "status": "INVALID_RECIPIENT", "message": "Valid recipient Ethereum/Web3 0x address is required."}), 400

        # 2b. Validate Client Tx Hash Format (if provided)
        if client_tx_hash:
            if not client_tx_hash.startswith("0x") or len(client_tx_hash) != 66:
                return jsonify({
                    "success": False,
                    "status": "INVALID_TX_HASH",
                    "message": "Invalid transaction hash. Must be a 66-character 0x-prefixed hex string."
                }), 400

        # 3. Emergency Stop Check (Blocks live withdrawals)
        is_emerg = is_effective_emergency_stop(user_settings, mode=mode)
        if is_emerg and mode == "LIVE":
            return jsonify({
                "success": False,
                "status": "BLOCKED_EMERGENCY_STOP",
                "message": "Treasury withdrawal blocked: Emergency Stop is active."
            }), 400

        # 4. Check available withdrawable profit
        target_mode = "MOCK" if (mode == "MOCK" or is_simulation) else "LIVE"
        withdrawable = get_withdrawable_profit(mode=target_mode, user_id=uid)
        if amount > withdrawable:
            return jsonify({
                "success": False,
                "status": "INSUFFICIENT_PROFIT",
                "message": f"Requested amount (${amount:.4f}) exceeds available withdrawable profit (${withdrawable:.4f})."
            }), 400

        # 5. Handle MOCK / Simulation Mode
        if mode == "MOCK" or is_simulation:
            # Paper mode: Truthfully record as SIMULATED, with NO fake hash
            record_id = record_treasury_withdrawal({
                "tx_hash": "",
                "chain_id": chain_id_val,
                "token": token,
                "amount": amount,
                "recipient_address": recipient,
                "status": "SIMULATED",
                "mode": "MOCK",
                "notes": f"Paper simulated withdrawal of ${amount:.4f} {token} (No blockchain funds moved)"
            }, user_id=uid)
            new_withdrawable = get_withdrawable_profit(mode="MOCK", user_id=uid)
            new_total_withdrawn = get_total_withdrawn(mode="MOCK", user_id=uid)
            return jsonify({
                "success": True,
                "status": "SIMULATED",
                "simulated": True,
                "message": f"Simulated withdrawal of ${amount:.4f} {token} recorded. No blockchain funds were moved.",
                "withdrawal": {
                    "id": record_id,
                    "tx_hash": "",
                    "token": token,
                    "amount": amount,
                    "recipient_address": recipient,
                    "chain_id": chain_id_val,
                    "status": "SIMULATED",
                    "mode": "MOCK"
                },
                "total_withdrawn_usdt": new_total_withdrawn,
                "withdrawable_profit_usdt": new_withdrawable
            }), 200

        # 6. LIVE Mode: Must submit or verify a REAL blockchain transaction
        if client_tx_hash:
            if not client_tx_hash.startswith("0x") or len(client_tx_hash) != 66:
                return jsonify({
                    "success": False,
                    "status": "INVALID_TX_HASH",
                    "message": "Invalid transaction hash. Must be a 66-character 0x-prefixed hex string."
                }), 400

            # Prevent duplicate accounting updates when the same transaction is processed more than once
            existing_rec = get_treasury_withdrawal_by_tx(client_tx_hash, user_id=uid)
            if existing_rec and existing_rec.get("status") == "CONFIRMED":
                return jsonify({
                    "success": True,
                    "status": "CONFIRMED",
                    "message": f"Withdrawal transaction {client_tx_hash} is already confirmed.",
                    "withdrawal": {
                        **existing_rec,
                        "explorer_tx_url": get_explorer_tx_url(existing_rec.get("chain_id", chain_id_val), client_tx_hash)
                    },
                    "total_withdrawn_usdt": get_total_withdrawn(mode="LIVE", user_id=uid),
                    "withdrawable_profit_usdt": get_withdrawable_profit(mode="LIVE", user_id=uid)
                }), 200
            
            # Verify client-provided hash on-chain
            from dex_engine import rpc_call
            receipt = rpc_call("eth_getTransactionReceipt", [client_tx_hash])
            if not receipt:
                return jsonify({
                    "success": False,
                    "pending": True,
                    "status": "PENDING",
                    "message": "Withdrawal transaction is still pending confirmation on the blockchain."
                }), 202

            status_val = receipt.get("status")
            is_success = (status_val == "0x1" or status_val == 1 or status_val is True)
            if not is_success:
                record_id = record_treasury_withdrawal({
                    "tx_hash": client_tx_hash,
                    "chain_id": chain_id_val,
                    "token": token,
                    "amount": amount,
                    "recipient_address": recipient,
                    "status": "FAILED",
                    "mode": "LIVE",
                    "notes": f"On-chain transaction {client_tx_hash} reverted"
                }, user_id=uid)
                return jsonify({
                    "success": False,
                    "status": "FAILED",
                    "tx_hash": client_tx_hash,
                    "message": f"Withdrawal transaction {client_tx_hash} reverted on-chain (status 0x0)."
                }), 400

            # Verified successful receipt!
            record_id = record_treasury_withdrawal({
                "tx_hash": client_tx_hash,
                "chain_id": chain_id_val,
                "token": token,
                "amount": amount,
                "recipient_address": recipient,
                "status": "CONFIRMED",
                "mode": "LIVE",
                "notes": f"Confirmed on-chain withdrawal of ${amount:.4f} {token} to {recipient[:6]}...{recipient[-4:]}"
            }, user_id=uid)
            return jsonify({
                "success": True,
                "status": "CONFIRMED",
                "message": f"Successfully verified on-chain withdrawal of ${amount:.4f} {token}.",
                "withdrawal": {
                    "id": record_id,
                    "tx_hash": client_tx_hash,
                    "token": token,
                    "amount": amount,
                    "recipient_address": recipient,
                    "chain_id": chain_id_val,
                    "status": "CONFIRMED",
                    "mode": "LIVE",
                    "explorer_tx_url": get_explorer_tx_url(chain_id_val, client_tx_hash)
                },
                "total_withdrawn_usdt": get_total_withdrawn(mode="LIVE", user_id=uid),
                "withdrawable_profit_usdt": get_withdrawable_profit(mode="LIVE", user_id=uid)
            }), 200

        # Subcase B2: Server execution
        # Check if contract and signing key are configured
        contract_address = (
            user_settings.get("contract_address")
            or getattr(config, "TREASURY_CONTRACT_ADDRESS", "")
            or getattr(config, "ARBITRAGE_CONTRACT_ADDRESS", "")
        ).strip()
        private_key = (
            getattr(config, "PRIVATE_KEY", None)
            if getattr(config, "PRIVATE_KEY", None) is not None
            else os.environ.get("PRIVATE_KEY", "")
        ).strip()

        missing = []
        if not contract_address or not contract_address.startswith("0x") or len(contract_address) != 42:
            missing.append("Smart contract address (TREASURY_CONTRACT_ADDRESS or ARBITRAGE_CONTRACT_ADDRESS)")
        if not private_key:
            missing.append("Wallet signing private key (PRIVATE_KEY)")

        if missing:
            return jsonify({
                "success": False,
                "status": "NOT_CONFIGURED",
                "message": f"Real blockchain withdrawal is not configured. Missing: {', '.join(missing)}."
            }), 400

        # Execute real on-chain withdrawal
        from treasury_execution import submit_blockchain_withdrawal
        exec_result = submit_blockchain_withdrawal(
            contract_address=contract_address,
            private_key=private_key,
            token_symbol=token,
            amount=amount,
            recipient=recipient,
            chain_id=chain_id_val
        )

        real_tx = exec_result.get("tx_hash", "")

        if not exec_result.get("success"):
            if real_tx:
                record_treasury_withdrawal({
                    "tx_hash": real_tx,
                    "chain_id": chain_id_val,
                    "token": token,
                    "amount": amount,
                    "recipient_address": recipient,
                    "status": "FAILED",
                    "mode": "LIVE",
                    "notes": f"On-chain execution failed: {exec_result.get('message', '')}"
                }, user_id=uid)
            return jsonify({
                "success": False,
                "status": exec_result.get("status", "FAILED"),
                "tx_hash": real_tx,
                "message": exec_result.get("message", "Blockchain withdrawal execution failed.")
            }), 400

        # Transaction succeeded and receipt status is confirmed
        actual_dest = exec_result.get("recipient") or recipient
        record_id = record_treasury_withdrawal({
            "tx_hash": real_tx,
            "chain_id": chain_id_val,
            "token": token,
            "amount": amount,
            "recipient_address": actual_dest,
            "status": "CONFIRMED",
            "mode": "LIVE",
            "notes": f"Confirmed on-chain withdrawal of ${amount:.4f} {token} to {actual_dest[:6]}...{actual_dest[-4:]}"
        }, user_id=uid)

        return jsonify({
            "success": True,
            "status": "CONFIRMED",
            "message": exec_result.get("message") or f"Successfully executed on-chain withdrawal of ${amount:.4f} {token} to {actual_dest[:6]}...{actual_dest[-4:]}.",
            "withdrawal": {
                "id": record_id,
                "tx_hash": real_tx,
                "token": token,
                "amount": amount,
                "recipient_address": actual_dest,
                "chain_id": chain_id_val,
                "status": "CONFIRMED",
                "mode": "LIVE",
                "explorer_tx_url": get_explorer_tx_url(chain_id_val, real_tx)
            },
            "total_withdrawn_usdt": get_total_withdrawn(mode="LIVE", user_id=uid),
            "withdrawable_profit_usdt": get_withdrawable_profit(mode="LIVE", user_id=uid)
        }), 200

    except Exception as exc:
        return jsonify({"success": False, "status": "ERROR", "message": f"Withdrawal error: {str(exc)}"}), 500


@app.route("/api/prices", methods=["GET"])
@require_user_auth
def prices_api():
    """Return live prices and reserves for all supported DEXes on the selected chain."""
    try:
        uid = g.user_id
        user_settings = load_all_bot_settings(user_id=uid)
        active_chain_id = int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
        client_chain_id = request.args.get("chain_id")
        if client_chain_id:
            try:
                cid = int(client_chain_id)
                if cid in config.CHAIN_REGISTRY:
                    active_chain_id = cid
            except (ValueError, TypeError):
                pass

        from dex_engine import get_all_dex_quotes
        pair_sel_p = _resolve_pair_selection(active_chain_id, user_settings, requested_symbol=request.args.get("symbol"))
        symbol_str = pair_sel_p["active_symbol"]
        parts = symbol_str.split("/")
        base_sym = parts[0] if len(parts) > 0 else "WETH"
        quote_sym = parts[1] if len(parts) > 1 else "USDT"
        try:
            trade_amt = float(request.args.get("amount") or user_settings.get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0)))
        except (ValueError, TypeError):
            trade_amt = float(user_settings.get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0)))
        p_mode = str(user_settings.get("trading_mode", getattr(config, "TRADING_MODE", "MOCK"))).upper()
        quotes = get_all_dex_quotes(trade_amt, base_sym, quote_sym, chain_id=active_chain_id, trading_mode=p_mode)
        chain_info = config.CHAIN_REGISTRY.get(active_chain_id, {})
        from arbitrage import enrich_dex_prices_for_chain
        raw_prices = {dex: q["spot_price"] for dex, q in quotes.items()}
        raw_reserves = {
            dex: {
                "base_reserve": float(q.get("base_reserve", 0.0)),
                "quote_reserve": float(q.get("quote_reserve", 0.0)),
                "pool_address": str(q.get("pool_address") or ""),
                "pool_liquidity": int(q.get("pool_liquidity") or 0),
                "pool_base_reserve": float(q.get("pool_base_reserve", 0.0) or 0.0),
                "pool_quote_reserve": float(q.get("pool_quote_reserve", 0.0) or 0.0),
                "pool_tvl_usd": float(q.get("pool_tvl_usd", 0.0) or 0.0),
                "source": q.get("source", "rpc"),
                "is_v3": bool(q.get("is_v3", False)),
                "fee_pct": q.get("fee_pct"),
                "fee_tier_bps": q.get("fee_tier_bps"),
                "is_dynamic_fee": bool(q.get("is_dynamic_fee", False)),
                "fee_label": q.get("fee_label"),
                "v3_adapter_configured": q.get("v3_adapter_configured"),
                "execution_status": q.get("execution_status"),
            }
            for dex, q in quotes.items()
        }
        dex_prices = enrich_dex_prices_for_chain(
            chain_id=active_chain_id,
            active_symbol=symbol_str,
            prices=raw_prices,
            reserves=raw_reserves,
            alt_fetch_amount=trade_amt,
            trading_mode=p_mode,
        )
        now_iso = utc_now_iso()
        now_ms = utc_now_ms()
        return jsonify({
            "success": True,
            "chain_id": active_chain_id,
            "chain_name": chain_info.get("name", "arbitrum"),
            "chain_label": chain_info.get("label", "Arbitrum One"),
            "symbol": symbol_str,
            "dexes": list(dex_prices.keys()),
            "dex_prices": dex_prices,
            "quotes": quotes,
            "prices": {dex: q["spot_price"] for dex, q in quotes.items()},
            "timestamp": now_ms,
            "server_time_utc": now_iso,
            "server_timestamp_ms": now_ms,
        })
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


# =====================================================
# ATOMIC TRADE & SIMULATION API
# =====================================================

@app.route("/api/arbitrage/execute", methods=["POST"])
@app.route("/api/trade", methods=["POST"])
@require_user_auth
def manual_trade_api():
    try:
        uid = g.user_id
        user_settings = load_all_bot_settings(user_id=uid)

        global_mode = str(getattr(config, "TRADING_MODE", "MOCK")).upper()
        user_mode = str(user_settings.get("trading_mode") or "MOCK").upper()
        mode = user_mode if user_mode in ("MOCK", "TESTNET", "LIVE") else global_mode

        is_emerg = is_effective_emergency_stop(user_settings, mode=mode)
        if is_emerg:
            return jsonify({
                "success": False,
                "status": "BLOCKED_EMERGENCY_STOP",
                "message": "Emergency Stop is active; trading is blocked."
            }), 400
        is_live_mode = (mode == "LIVE")
        is_armed = bool(user_settings.get("live_trading_armed", False))
        if mode in ("LIVE", "TESTNET") and not is_armed:
            return jsonify({
                "success": False,
                "status": "NOT_ARMED",
                "message": f"{mode} trading is not armed. Both trading_mode == {mode} and live_trading_armed == true are required."
            }), 400

        req_data = request.get_json(silent=True) or {}
        raw_amt = req_data.get("amount_usdt") if req_data.get("amount_usdt") is not None else req_data.get("trade_amount")
        custom_amount = raw_amt

        if custom_amount is not None:
            try:
                custom_amount = float(custom_amount)
                if custom_amount <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                return jsonify({"success": False, "message": "Invalid trade amount."}), 400

        req_slippage_raw = req_data.get("slippage_pct")
        eff_slippage_pct = None
        if req_slippage_raw is not None and str(req_slippage_raw).strip() != "":
            try:
                eff_slippage_pct = max(0.01, min(50.0, float(req_slippage_raw)))
            except (TypeError, ValueError):
                eff_slippage_pct = None

        force_execute = (
            (req_data.get("force_execute") is True)
            or (str(req_data.get("force_execute", "")).strip().lower() in ("1", "true", "yes", "on"))
        )

        # Router validation guard (Phase 8)
        raw_chain_id = req_data.get("chain_id")
        if raw_chain_id is not None:
            try:
                active_cid = int(raw_chain_id)
            except (TypeError, ValueError):
                return jsonify({
                    "success": False,
                    "status": "INVALID_CHAIN_ID",
                    "message": "Invalid chain_id provided."
                }), 400
        else:
            active_cid = int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))

        # Sizing guard: If wallet has a positive balance, dynamically calculate the safe trade amount
        # from whatever USDT/USDC balance is actually available (e.g. 0.01, 0.05, 0.1, etc.)
        if mode in ("LIVE", "TESTNET"):
            try:
                from wallet_manager import get_wallet_balances
                wb = get_wallet_balances(wallet_address=user_settings.get("wallet_address") or None, chain_id=active_cid, user_id=uid)
                if wb.get("is_connected"):
                    avail_bal = float(wb.get("total_stable_usdt", 0.0))
                    if avail_bal > 0:
                        custom_amount = calculate_dynamic_trade_amount(
                            avail_bal,
                            requested_amount=custom_amount,
                            max_trade_amount=user_settings.get("max_trade_amount"),
                        )
            except Exception:
                pass

        if mode == "LIVE" and config.is_chain_testnet(active_cid):
            return jsonify({
                "success": False,
                "status": "BLOCKED_MODE_CHAIN",
                "message": f"TRADING_MODE=LIVE cannot execute on testnet chain {active_cid}."
            }), 400
        if mode == "TESTNET" and not config.is_chain_testnet(active_cid):
            return jsonify({
                "success": False,
                "status": "BLOCKED_MODE_CHAIN",
                "message": f"TRADING_MODE=TESTNET cannot execute on mainnet chain {active_cid}."
            }), 400

        is_routers_valid, router_reason, _ = config.validate_chain_dex_routers(active_cid)
        if not is_routers_valid:
            return jsonify({
                "success": False,
                "status": "ARBITRAGE_UNAVAILABLE",
                "message": router_reason
            }), 400

        req_trade_symbol = str(req_data.get("pair") or req_data.get("symbol") or "").strip()
        pair_sel_trade = _resolve_pair_selection(
            active_cid,
            user_settings,
            requested_symbol=req_trade_symbol or None,
        )
        market = analyze_market(
            custom_amount=custom_amount,
            chain_id=active_cid,
            user_id=uid,
            symbol=pair_sel_trade["analyze_symbol"],
            trading_mode=mode,
            scan_all_pairs=pair_sel_trade["scan_all_pairs"],
        )
        req_buy_dex = str(req_data.get("buy_dex") or (user_settings.get("preferred_buy_dex") if pair_sel_trade["pair_mode"] == "manual" else "") or "").strip()
        req_sell_dex = str(req_data.get("sell_dex") or (user_settings.get("preferred_sell_dex") if pair_sel_trade["pair_mode"] == "manual" else "") or "").strip()
        if req_buy_dex and req_sell_dex:
            pin_sym = req_trade_symbol if (req_trade_symbol and req_trade_symbol.upper() != "AUTO") else (pair_sel_trade["active_symbol"] if req_trade_symbol.upper() != "AUTO" else "")
            _apply_preferred_route(
                market,
                buy_dex=req_buy_dex,
                sell_dex=req_sell_dex,
                symbol=pin_sym,
            )
            # Honor explicit user DEX overrides even if filtered out of top opportunities
            if isinstance(market, dict) and req_data.get("buy_dex") and req_data.get("sell_dex"):
                cur_br = dict(market.get("best_route") or {})
                if cur_br.get("buy_dex") != req_buy_dex or cur_br.get("sell_dex") != req_sell_dex or (pin_sym and cur_br.get("token_pair") != pin_sym):
                    cur_br["buy_dex"] = req_buy_dex
                    cur_br["sell_dex"] = req_sell_dex
                    if pin_sym:
                        cur_br["token_pair"] = pin_sym
                    cur_br["chain_id"] = active_cid
                    if custom_amount is not None:
                        cur_br["amount_in"] = custom_amount
                    # Clear cached pre-eval profitability from previous route so Gate 6+7+8 evaluates the overridden DEX pair fresh
                    cur_br["is_profitable"] = True
                    cur_br.pop("net_profit_usdt", None)
                    market["best_route"] = cur_br
                    market["buy_dex"] = req_buy_dex
                    market["sell_dex"] = req_sell_dex
                    if pin_sym:
                        market["token_pair"] = pin_sym
        if not market:
            return jsonify({"success": False, "message": "Unable to fetch on-chain DEX reserves."}), 503

        if not market.get("arbitrage_available", True):
            return jsonify({
                "success": False,
                "status": "ARBITRAGE_UNAVAILABLE",
                "message": market.get("message", "Arbitrage unavailable: fewer than two valid DEX routers configured.")
            }), 400

        if mode in ("LIVE", "TESTNET") and not getattr(config, "PRIVATE_KEY", "").strip():
            best_r = market.get("best_route")
            if isinstance(best_r, dict):
                best_r["allow_unsigned_tx"] = True
            else:
                market["allow_unsigned_tx"] = True

        result = execute_real_trade(
            market,
            custom_amount=custom_amount,
            is_manual=True,
            user_id=uid,
            force_execute=force_execute,
            slippage_pct=eff_slippage_pct,
        )
        user_last_trade_results[uid] = result
        best = market.get("best_route") or {}
        route_name = f"{best.get('buy_dex', 'Uniswap_V2')} -> {best.get('sell_dex', 'SushiSwap_V2')}"
        amt = float(custom_amount or best.get("amount_in", getattr(config, "DEFAULT_TRADE_AMOUNT", 10.0)))
        np = float(best.get("net_profit_usdt", 0.0))

        if result.get("success"):
            user_execution_statuses[uid] = "ATOMIC TRADE FILLED"
            t = result.get("trade", {})
            _ex_q = _resolve_active_quote_token(result.get("funding_token") or result.get("quote_symbol") or best.get("token_pair"))
            record_execution_event(
                event_type="TRADE_FILLED",
                route=route_name,
                amount_in=amt,
                net_profit=np,
                status="FILLED",
                reason=f"Profit: +${t.get('net_profit', 0):.4f} {_ex_q}",
                tx_hash=t.get("tx_hash", ""),
                user_id=uid
            )
        elif result.get("status") in ("TRADE SKIPPED", "INSUFFICIENT BALANCE"):
            reason = result.get("skip_reason") or result.get("message") or "Trade conditions not met"
            clean_reason = reason
            for pfx in ("INSUFFICIENT BALANCE:", "SKIP:", "Execution skipped:"):
                if clean_reason.startswith(pfx):
                    clean_reason = clean_reason[len(pfx):].strip()

            is_insufficient = "INSUFFICIENT BALANCE" in reason or result.get("status") == "INSUFFICIENT BALANCE"
            if is_insufficient:
                user_execution_statuses[uid] = f"INSUFFICIENT BALANCE: {clean_reason}"
                event_type = "INSUFFICIENT_BALANCE"
                audit_status = "INSUFFICIENT_BALANCE"
            else:
                user_execution_statuses[uid] = f"TRADE SKIPPED: {clean_reason}"
                event_type = "TRADE_SKIPPED"
                audit_status = "SKIPPED"

            record_execution_event(
                event_type=event_type,
                route=route_name,
                amount_in=amt,
                net_profit=np,
                status=audit_status,
                reason=clean_reason,
                user_id=uid
            )
        elif result.get("status") in ("LIVE_SIGNER_REQUIRED", "UNSIGNED_TX_READY"):
            user_execution_statuses[uid] = "ROUTED_TO_METAMASK: Forwarded for client wallet signature"
            record_execution_event(
                event_type="SIGNER_FORWARD",
                route=route_name,
                amount_in=amt,
                net_profit=np,
                status="METAMASK",
                reason="Prepared unsigned transaction / forwarded to connected MetaMask wallet for non-custodial signature",
                user_id=uid
            )
        else:
            msg = result.get("message", "Execution error")
            user_execution_statuses[uid] = f"TRADE FAILED: {msg}"
            record_execution_event(
                event_type="TRADE_FAILED",
                route=route_name,
                amount_in=amt,
                net_profit=np,
                status="FAILED",
                reason=msg,
                user_id=uid
            )

        status_code = 200 if (result.get("success") or result.get("status") in ("LIVE_SIGNER_REQUIRED", "UNSIGNED_TX_READY")) else 400
        return jsonify(result), status_code
    except Exception as exc:
        return jsonify({"success": False, "message": f"Trade execution error: {str(exc)}"}), 500


@app.route("/api/trade/confirm-live", methods=["POST"])
@require_user_auth
def confirm_live_trade_api():
    """Verify and commit a real on-chain transaction executed via MetaMask or direct Web3 wallet strictly for authenticated user."""
    try:
        uid = g.user_id
        user_settings = load_all_bot_settings(user_id=uid)

        is_emerg = is_effective_emergency_stop(user_settings, mode="LIVE")
        if is_emerg:
            return jsonify({
                "success": False,
                "status": "BLOCKED_EMERGENCY_STOP",
                "message": "Emergency Stop is active; trade confirmation blocked."
            }), 400

        req = request.get_json(silent=True) or {}
        tx_hash = (req.get("tx_hash") or "").strip()
        if not tx_hash or not tx_hash.startswith("0x") or len(tx_hash) != 66:
            return jsonify({
                "success": False,
                "message": "Invalid transaction hash. Must be a 66-character 0x-prefixed hex string."
            }), 400

        target_chain_id = int(req.get("chain_id") or user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
        is_routers_valid, router_reason, _ = config.validate_chain_dex_routers(target_chain_id)
        if not is_routers_valid:
            return jsonify({
                "success": False,
                "status": "ARBITRAGE_UNAVAILABLE",
                "message": router_reason
            }), 400

        from dex_engine import rpc_call
        receipt = rpc_call("eth_getTransactionReceipt", [tx_hash], chain_id=target_chain_id)
        if not receipt:
            return jsonify({
                "success": False,
                "pending": True,
                "message": "Transaction is still pending confirmation on the blockchain. Please wait a few seconds and retry."
            }), 202

        status_val = receipt.get("status")
        is_success = (status_val == "0x1" or status_val == 1 or status_val is True)
        if not is_success:
            record_execution_event(
                event_type="LIVE_TRADE_REVERTED",
                route=f"{req.get('buy_dex', 'Uniswap_V2')}->{req.get('sell_dex', 'SushiSwap_V2')}",
                amount_in=float(req.get("amount_in", 0.0)),
                net_profit=0.0,
                status="REVERTED",
                reason="Transaction reverted on-chain (EVM status 0x0)",
                tx_hash=tx_hash,
                user_id=uid
            )
            send_trade_email_async({
                "status": "REVERTED",
                "chain_id": target_chain_id,
                "buy_dex": req.get("buy_dex") or "Uniswap_V2",
                "sell_dex": req.get("sell_dex") or "SushiSwap_V2",
                "token_pair": req.get("token_pair") or user_settings.get("symbol", getattr(config, "SYMBOL", "WETH/USDC")),
                "amount_in": float(req.get("amount_in", 0.0)),
                "spread_pct": float(req.get("spread_pct", 0.0)),
                "gas_cost_usdt": 0.0,
                "net_profit": 0.0,
                "tx_hash": tx_hash,
                "reason": "Transaction reverted on-chain (EVM status 0x0)",
            })
            return jsonify({
                "success": False,
                "status": "REVERTED",
                "message": f"Transaction {tx_hash[:10]}... reverted on-chain. Capital was preserved, but network gas was consumed."
            }), 400

        gas_used = int(str(receipt.get("gasUsed", "0x0")), 16) if isinstance(receipt.get("gasUsed"), str) else int(receipt.get("gasUsed", 0))
        effective_gas_price = receipt.get("effectiveGasPrice") or receipt.get("gasPrice") or "0x0"
        gas_price_wei = int(str(effective_gas_price), 16) if isinstance(effective_gas_price, str) else int(effective_gas_price)
        gas_price_gwei = round(gas_price_wei / 1e9, 4)
        gas_cost_eth = (gas_used * gas_price_wei) / 1e18

        # Query live ETH spot price for accurate USD conversion
        market = analyze_market(custom_amount=float(req.get("amount_in", config.DEFAULT_TRADE_AMOUNT)), chain_id=target_chain_id)
        eth_price = 3000.0
        if market and market.get("best_route"):
            eth_price = float(market["best_route"].get("buy_price") or 3000.0)

        gas_cost_usdt = round(gas_cost_eth * eth_price, 4)
        amount_in = float(req.get("amount_in", 1.0))

        # Reject direct single-leg router swaps: only atomic contract transactions are valid arbitrage
        receipt_to = str(receipt.get("to") or "").lower()
        chain_routers = config.CHAIN_REGISTRY.get(target_chain_id, {}).get("routers", {})
        known_routers = [r.lower() for r in chain_routers.values() if isinstance(r, str) and r]
        if receipt_to and receipt_to in known_routers:
            record_execution_event(
                event_type="DIRECT_ROUTER_SWAP_REJECTED",
                route=f"{req.get('buy_dex', 'Uniswap_V2')}->{req.get('sell_dex', 'SushiSwap_V2')}",
                amount_in=amount_in,
                net_profit=0.0,
                status="REJECTED",
                reason="Direct single-leg DEX router swap rejected: only atomic smart-contract arbitrage is allowed.",
                tx_hash=tx_hash,
                user_id=uid
            )
            return jsonify({
                "success": False,
                "status": "DIRECT_ROUTER_SWAP_REJECTED",
                "message": (
                    f"Transaction {tx_hash[:10]}... was sent directly to a DEX router ({receipt_to}). "
                    "Direct single-leg swaps cannot be confirmed as arbitrage trades."
                )
            }), 400

        # Require valid deployed DexArbitrage contract address and matching recipient
        expected_contract = resolve_user_contract_address(user_settings, target_chain_id).strip().lower()
        if not expected_contract or expected_contract == "0x0000000000000000000000000000000000000000" or not config.is_valid_ethereum_address(expected_contract):
            record_execution_event(
                event_type="CONTRACT_REQUIRED",
                route=f"{req.get('buy_dex', 'Uniswap_V2')}->{req.get('sell_dex', 'SushiSwap_V2')}",
                amount_in=amount_in,
                net_profit=0.0,
                status="REJECTED",
                reason="Missing configured DexArbitrage contract address; cannot verify on-chain ArbitrageExecuted event.",
                tx_hash=tx_hash,
                user_id=uid
            )
            return jsonify({
                "success": False,
                "status": "CONTRACT_REQUIRED",
                "message": "A deployed DexArbitrage contract address is required to verify and confirm live arbitrage trades."
            }), 400

        if receipt_to != expected_contract:
            record_execution_event(
                event_type="INVALID_RECIPIENT_CONTRACT",
                route=f"{req.get('buy_dex', 'Uniswap_V2')}->{req.get('sell_dex', 'SushiSwap_V2')}",
                amount_in=amount_in,
                net_profit=0.0,
                status="REJECTED",
                reason=f"Transaction recipient ({receipt_to}) does not match configured DexArbitrage contract ({expected_contract}).",
                tx_hash=tx_hash,
                user_id=uid
            )
            return jsonify({
                "success": False,
                "status": "INVALID_RECIPIENT_CONTRACT",
                "message": (
                    f"Transaction {tx_hash[:10]}... recipient ({receipt_to}) does not match "
                    f"the configured DexArbitrage contract ({expected_contract})."
                )
            }), 400

        # Decode ArbitrageExecuted log strictly from expected_contract (never trust client-supplied profit)
        decoded_profit = None
        try:
            import live_executor
            if live_executor._HAS_WEB3:
                w3 = live_executor.get_w3(chain_id=target_chain_id)
                arb_c = w3.eth.contract(address=w3.to_checksum_address(expected_contract), abi=live_executor.ARB_ABI)
                evs = arb_c.events.ArbitrageExecuted().process_receipt(receipt, errors=live_executor.DISCARD)
                if evs:
                    pair_sym = req.get("token_pair") or user_settings.get("symbol", getattr(config, "SYMBOL", "WETH/USDT"))
                    quote_sym = pair_sym.split("/")[1] if "/" in pair_sym else "USDT"
                    chain_tokens = config.CHAIN_REGISTRY.get(target_chain_id, {}).get("tokens", config.TOKEN_REGISTRY)
                    dec = int(chain_tokens.get(quote_sym, {}).get("decimals", 6))
                    from dex_engine import from_raw_units
                    decoded_profit = float(from_raw_units(evs[0]["args"]["netProfit"], dec))
        except Exception:
            pass

        if decoded_profit is None:
            return jsonify({
                "success": False,
                "status": "UNVERIFIED_ARBITRAGE_RECEIPT",
                "message": (
                    f"Transaction {tx_hash[:10]}... confirmed on-chain, but no verified ArbitrageExecuted "
                    "event was found from the configured DexArbitrage contract. Profit cannot be verified."
                )
            }), 400

        gross_profit = float(decoded_profit)

        amount_out = float(req.get("amount_out", amount_in + gross_profit))
        verified_net_profit = round(gross_profit - gas_cost_usdt, 4)

        chain_id = target_chain_id
        buy_dex = req.get("buy_dex") or "Uniswap_V2"
        sell_dex = req.get("sell_dex") or "SushiSwap_V2"
        token_pair = req.get("token_pair") or user_settings.get("symbol", getattr(config, "SYMBOL", "WETH/USDT"))
        chain_label = config.CHAIN_REGISTRY.get(chain_id, {}).get("label", "Blockchain")

        trade_data = {
            "tx_hash": tx_hash,
            "chain_id": chain_id,
            "buy_dex": buy_dex,
            "sell_dex": sell_dex,
            "token_pair": token_pair,
            "amount_in": amount_in,
            "amount_out": amount_out,
            "gross_profit": gross_profit,
            "net_profit": verified_net_profit,
            "gas_used": gas_used,
            "gas_price_gwei": gas_price_gwei,
            "gas_cost_usdt": gas_cost_usdt,
            "price_impact": float(req.get("price_impact", 0.0)),
            "slippage": float(req.get("slippage", user_settings.get("slippage_pct", getattr(config, "SLIPPAGE_PCT", 0.5)))),
            "mode": "LIVE",
            "created_at": utc_now_iso(),
        }

        # STRICT PROFITABILITY GATE: Never confirm a trade with zero or negative net profit!
        if verified_net_profit <= 0:
            trade_data["status"] = "UNPROFITABLE"
            save_trade(trade_data, user_id=uid)
            record_execution_event(
                event_type="LIVE_TRADE_UNPROFITABLE",
                route=f"{buy_dex}->{sell_dex}",
                amount_in=amount_in,
                net_profit=verified_net_profit,
                status="UNPROFITABLE",
                reason=f"Transaction confirmed on {chain_label} but net profit is negative (-${abs(verified_net_profit):.4f} USDT) after ${gas_cost_usdt:.4f} gas fee.",
                tx_hash=tx_hash,
                user_id=uid
            )
            return jsonify({
                "success": False,
                "status": "UNPROFITABLE_EXECUTION",
                "trade": trade_data,
                "message": f"Transaction mined on {chain_label}, but net profit is negative (-${abs(verified_net_profit):.4f} USDT) after ${gas_cost_usdt:.4f} gas fee. Rejected from profitable trade confirmations."
            }), 400

        # Successful confirmed profitable trade
        trade_data["status"] = "CONFIRMED"
        trade_id = save_trade(trade_data, user_id=uid)
        trade_data["id"] = trade_id

        record_execution_event(
            event_type="LIVE_TRADE_CONFIRMED",
            route=f"{buy_dex}->{sell_dex}",
            amount_in=amount_in,
            net_profit=verified_net_profit,
            status="CONFIRMED",
            reason=f"Verified on-chain receipt ({gas_used} gas used, ${gas_cost_usdt} gas fee)",
            tx_hash=tx_hash,
            user_id=uid
        )
        send_trade_email_async({
            **trade_data,
            "spread_pct": float(req.get("spread_pct", 0.0)),
        })

        return jsonify({
            "success": True,
            "trade_id": trade_id,
            "trade": trade_data,
            "message": f"Real on-chain trade verified on {chain_label}! Gas: ${gas_cost_usdt:.4f} USDT, Net PnL: +${verified_net_profit:.4f} USDT."
        })
    except Exception as exc:
        return jsonify({"success": False, "message": f"Receipt confirmation error: {str(exc)}"}), 500


@app.route("/api/trade/simulate", methods=["POST"])
@require_user_auth
def simulate_trade_api():
    """Simulate atomic arbitrage trade without broadcasting or recording."""
    try:
        uid = g.user_id
        user_settings = load_all_bot_settings(user_id=uid)
        req_data = request.get_json(silent=True) or {}
        custom_amount = float(req_data.get("trade_amount", user_settings.get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0))))
        sim_cid = int(req_data.get("chain_id") or user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
        if sim_cid not in config.CHAIN_REGISTRY:
            sim_cid = int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
        sim_mode = str(user_settings.get("trading_mode", getattr(config, "TRADING_MODE", "MOCK"))).upper()
        req_sim_sym = str(req_data.get("symbol") or "").strip()
        pair_sel_sim = _resolve_pair_selection(sim_cid, user_settings, requested_symbol=req_sim_sym or None)
        market = analyze_market(
            custom_amount=custom_amount,
            chain_id=sim_cid,
            user_id=uid,
            symbol=pair_sel_sim["analyze_symbol"],
            trading_mode=sim_mode,
            scan_all_pairs=pair_sel_sim["scan_all_pairs"],
        )
        if not market:
            return jsonify({"success": False, "message": "Could not scan DEX pools."}), 503

        req_buy_dex = str(req_data.get("buy_dex") or (user_settings.get("preferred_buy_dex") if pair_sel_sim["pair_mode"] == "manual" else "") or "").strip()
        req_sell_dex = str(req_data.get("sell_dex") or (user_settings.get("preferred_sell_dex") if pair_sel_sim["pair_mode"] == "manual" else "") or "").strip()
        if req_buy_dex and req_sell_dex:
            _apply_preferred_route(market, buy_dex=req_buy_dex, sell_dex=req_sell_dex)

        best = market.get("best_route", {})
        plan = {
            "symbol": best.get("token_pair") or pair_sel_sim["active_symbol"],
            "buy_dex": req_buy_dex or best.get("buy_dex", "Uniswap_V2"),
            "sell_dex": req_sell_dex or best.get("sell_dex", "SushiSwap_V2"),
            "amount_in": custom_amount,
            "gross_return_usdt": best.get("gross_return_usdt", custom_amount + 1.0),
            "net_profit_usdt": best.get("net_profit_usdt", 0.50),
        }
        sim = simulate_atomic_arbitrage(plan)
        if isinstance(sim, dict):
            sim.setdefault("symbol", plan["symbol"])
        return jsonify(sim)
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


# =====================================================
# NON-CUSTODIAL WALLET & CONTRACT API
# =====================================================

@app.route("/api/wallet", methods=["GET"])
@require_user_auth
def wallet_api():
    try:
        uid = g.user_id
        user_settings = load_all_bot_settings(user_id=uid)
        user_addr = (user_settings.get("wallet_address") or "").strip()
        cid = int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
        client_chain_id = request.args.get("chain_id")
        if client_chain_id:
            try:
                parsed_cid = int(client_chain_id)
                if parsed_cid in config.CHAIN_REGISTRY:
                    cid = parsed_cid
            except (ValueError, TypeError):
                pass

        from arbitrage import _resolve_eth_ref_price
        eth_price = float(_resolve_eth_ref_price(cid, base_sym="WETH"))
        wallet = get_wallet_balances(eth_price, wallet_address=user_addr or None, chain_id=cid, user_id=uid)
        return jsonify({"success": True, "wallet": wallet})
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


@app.route("/api/wallet/connect", methods=["POST"])
@require_user_auth
def wallet_connect_api():
    """Register client-connected MetaMask wallet address for authenticated user."""
    try:
        uid = g.user_id
        req_data = request.get_json(silent=True) or {}
        address = (req_data.get("address") or "").strip()

        if not address or not address.startswith("0x") or len(address) != 42:
            return jsonify({
                "success": False,
                "message": "Invalid Ethereum address format (must be 42 characters starting with 0x)."
            }), 400

        save_bot_setting("wallet_address", address, user_id=uid)

        user_settings = load_all_bot_settings(user_id=uid)
        chain_id = req_data.get("chain_id")
        client_chain_id = int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
        if chain_id is not None:
            try:
                parsed_cid = int(chain_id)
                if parsed_cid in config.CHAIN_REGISTRY:
                    save_bot_setting("chain_id", parsed_cid, user_id=uid)
                    client_chain_id = parsed_cid
            except (ValueError, TypeError):
                pass

        from dex_engine import get_all_dex_quotes
        sym = user_settings.get("symbol", getattr(config, "SYMBOL", "WETH/USDT"))
        parts = sym.split("/")
        base_sym = parts[0] if len(parts) > 0 else "WETH"
        quote_sym = parts[1] if len(parts) > 1 else "USDT"
        try:
            quotes = get_all_dex_quotes(100.0, base_sym, quote_sym, chain_id=client_chain_id)
            eth_price = list(quotes.values())[0]["spot_price"] if quotes else 3000.0
        except Exception:
            eth_price = 3000.0

        wallet = get_wallet_balances(
            eth_price,
            wallet_address=address,
            chain_id=client_chain_id,
            user_id=uid,
            force_refresh=True,
        )

        return jsonify({
            "success": True,
            "message": f"Wallet connected: {address[:6]}...{address[-4:]}",
            "address": address,
            "chain_id": client_chain_id,
            "wallet": wallet,
        })
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


@app.route("/api/wallet/disconnect", methods=["POST"])
@require_user_auth
def wallet_disconnect_api():
    """Disconnect active wallet and reset session to non-custodial zero balance for authenticated user."""
    try:
        uid = g.user_id
        save_bot_setting("wallet_address", "", user_id=uid)
        user_settings = load_all_bot_settings(user_id=uid)
        cid = int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))

        from dex_engine import get_all_dex_quotes
        sym = user_settings.get("symbol", getattr(config, "SYMBOL", "WETH/USDT"))
        parts = sym.split("/")
        base_sym = parts[0] if len(parts) > 0 else "WETH"
        quote_sym = parts[1] if len(parts) > 1 else "USDT"
        quotes = get_all_dex_quotes(100.0, base_sym, quote_sym, chain_id=cid)
        eth_price = list(quotes.values())[0]["spot_price"] if quotes else 3000.0
        wallet = get_wallet_balances(eth_price, wallet_address=None, chain_id=cid, user_id=uid)

        return jsonify({
            "success": True,
            "message": "Wallet disconnected successfully.",
            "wallet": wallet
        })
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


@app.route("/api/contract", methods=["GET"])
@require_user_auth
def contract_api():
    """Return DexArbitrage smart contract metadata and ABI scoped to authenticated user."""
    uid = g.user_id
    user_settings = load_all_bot_settings(user_id=uid)
    active_cid = int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
    req_cid = request.args.get("chain_id")
    if req_cid:
        try:
            parsed_cid = int(req_cid)
            if parsed_cid in config.CHAIN_REGISTRY:
                active_cid = parsed_cid
        except (TypeError, ValueError):
            pass
    chain_info = config.CHAIN_REGISTRY.get(active_cid, {})
    contract_addr = config.to_checksum_address(resolve_user_contract_address(user_settings, active_cid))
    routers = chain_info.get("routers") or getattr(config, "DEX_ROUTERS", {})
    factories = chain_info.get("factories") or getattr(config, "DEX_FACTORIES", {})
    return jsonify({
        "success": True,
        "contract_address": contract_addr,
        "contract_addresses": user_settings.get("contract_addresses", {}),
        "chain_id": active_cid,
        "chain": chain_info.get("name", config.DEFAULT_CHAIN),
        "abi": DEX_ARBITRAGE_ABI,
        "routers": routers,
        "factories": factories,
    })


@app.route("/api/contract/artifact", methods=["GET"])
@require_user_auth
def contract_artifact_api():
    """Return compiled DexArbitrage.sol ABI & bytecode for client-side MetaMask deployment."""
    try:
        from dex_contract import load_dex_arbitrage_artifact
        artifact = load_dex_arbitrage_artifact()
        return jsonify({
            "success": True,
            "contractName": artifact["contractName"],
            "compilerVersion": artifact.get("compilerVersion", ""),
            "sourceHash": artifact.get("sourceHash", ""),
            "abi": artifact["abi"],
            "bytecode": artifact["bytecode"],
        })
    except FileNotFoundError as exc:
        return jsonify({"success": False, "message": str(exc)}), 503
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


@app.route("/api/contract/v3-adapter-artifact", methods=["GET"])
@require_user_auth
def v3_adapter_artifact_api():
    """Return compiled V3ToV2RouterAdapter.sol ABI, bytecode, and Arbitrum constructor presets."""
    try:
        from dex_contract import load_v3_adapter_artifact
        artifact = load_v3_adapter_artifact()
        cid_raw = request.args.get("chain_id")
        try:
            cid = int(cid_raw) if cid_raw is not None else 42161
        except (TypeError, ValueError):
            cid = 42161
        v3_map = config.CHAIN_REGISTRY.get(cid, {}).get("v3_protocols") or config.CHAIN_REGISTRY.get(42161, {}).get("v3_protocols") or {}
        uni_v3 = v3_map.get("Uniswap_V3", {})
        cake_v3 = v3_map.get("PancakeSwap_V3", {})
        return jsonify({
            "success": True,
            "contractName": artifact["contractName"],
            "compilerVersion": artifact.get("compilerVersion", ""),
            "sourceHash": artifact.get("sourceHash", ""),
            "abi": artifact["abi"],
            "bytecode": artifact["bytecode"],
            "chain_id": cid,
            "constructor_presets": {
                "Uniswap_V3": {
                    "v3Router": str(uni_v3.get("swap_router") or "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45"),
                    "quoterV2": str(uni_v3.get("quoter_v2") or "0x61fFE014bA17989E743c5F6cB21bF9697530B21e"),
                    "isSwapRouter02": True,
                },
                "PancakeSwap_V3": {
                    "v3Router": str(cake_v3.get("swap_router") or "0x1b81D678ffb9C0263b24A97847620C99d213eB14"),
                    "quoterV2": str(cake_v3.get("quoter_v2") or "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997"),
                    "isSwapRouter02": False,
                },
            },
        })
    except FileNotFoundError as exc:
        return jsonify({"success": False, "message": str(exc)}), 503
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


def _sanitize_rpc_url(url: str) -> str:
    """Strip credentials, API-key paths, and query strings from RPC URLs before exposure."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme and parsed.netloc:
        host = parsed.hostname or parsed.netloc
        if parsed.port:
            host = f"{host}:{parsed.port}"
        has_secret_suffix = bool((parsed.path and parsed.path != "/") or parsed.query or parsed.fragment)
        return f"{parsed.scheme}://{host}/***" if has_secret_suffix else f"{parsed.scheme}://{host}"
    return "[REDACTED]"


@app.route("/api/rpc-status", methods=["GET"])
def rpc_status_api():
    """Check blockchain RPC connection, block height, and gas fee."""
    try:
        block_num = get_block_number()
        wei, gwei = get_gas_price()
        return jsonify({
            "success": True,
            "connected": block_num > 0,
            "rpc_url": _sanitize_rpc_url(config.RPC_URL),
            "chain_id": config.CHAIN_ID,
            "chain": config.DEFAULT_CHAIN,
            "block_number": block_num,
            "gas_price_wei": wei,
            "gas_price_gwei": gwei,
        })
    except Exception as exc:
        return jsonify({
            "success": False,
            "connected": False,
            "error": str(exc),
            "rpc_url": config.RPC_URL
        }), 503


# =====================================================
# SETTINGS & CONTROLS API
# =====================================================

def current_settings(user_id: Optional[int] = None) -> Dict[str, Any]:
    if user_id is None:
        try:
            from flask import g
            if hasattr(g, "user_id") and isinstance(g.user_id, int):
                user_id = g.user_id
        except Exception:
            pass

    user_settings = load_all_bot_settings(user_id=user_id) if user_id else {}
    cid = int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
    chain_info = config.CHAIN_REGISTRY.get(cid, {})

    global_max_trade = float(getattr(config, "MAX_TRADE_AMOUNT", 20.0))
    raw_user_max_trade = user_settings.get("max_trade_amount")
    try:
        eff_max_trade = min(global_max_trade, float(raw_user_max_trade)) if raw_user_max_trade is not None and float(raw_user_max_trade) > 0 else global_max_trade
    except (TypeError, ValueError):
        eff_max_trade = global_max_trade

    global_max_loss = float(getattr(config, "MAX_DAILY_LOSS_USDT", 10.0))
    raw_user_max_loss = user_settings.get("max_daily_loss")
    try:
        eff_max_loss = min(global_max_loss, float(raw_user_max_loss)) if raw_user_max_loss is not None and float(raw_user_max_loss) > 0 else global_max_loss
    except (TypeError, ValueError):
        eff_max_loss = global_max_loss

    global_mode = str(getattr(config, "TRADING_MODE", "MOCK")).upper()
    user_mode = str(user_settings.get("trading_mode", "MOCK")).upper() if user_settings else global_mode
    eff_mode = user_mode if user_mode in ("MOCK", "TESTNET", "LIVE") else global_mode
    resolved_contract = resolve_user_contract_address(user_settings, cid) if user_settings else str(getattr(config, "ARBITRAGE_CONTRACT_ADDRESS", ""))

    pair_sel = _resolve_pair_selection(cid, user_settings)
    return {
        "auto_trade": bool(user_settings.get("auto_trade", False)),
        "auto_trade_enabled": bool(user_settings.get("auto_trade", False)),
        "live_trading_armed": bool(user_settings.get("live_trading_armed", False)),
        "trading_mode": str(user_settings.get("trading_mode", "MOCK")),
        "min_profit": float(user_settings.get("min_profit", getattr(config, "MIN_PROFIT_USDT", 0.0003))),
        "min_net_profit_pct": config.get_min_net_profit_pct(user_settings),
        "min_pool_liquidity_usd": config.get_min_pool_liquidity_usd(user_settings),
        "low_fee_v3_only": config.get_low_fee_v3_only(user_settings),
        "min_profit_percent": float(user_settings.get("min_profit_percent", getattr(config, "MIN_PROFIT_PERCENT", 0.005))),
        "trade_amount": float(user_settings.get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0))),
        "min_trade_amount": getattr(config, "MIN_TRADE_AMOUNT", 0.0001),
        "max_trade_amount": eff_max_trade,
        "max_daily_loss": eff_max_loss,
        "slippage_pct": float(user_settings.get("slippage_pct", getattr(config, "SLIPPAGE_PCT", 0.50))),
        "max_price_impact_pct": float(user_settings.get("max_price_impact_pct", getattr(config, "MAX_PRICE_IMPACT_PCT", 1.00))),
        "max_gas_price_gwei": config.get_max_gas_price_gwei(user_settings),
        "cooldown": getattr(config, "AUTO_TRADE_COOLDOWN", 15),
        "symbol": pair_sel["active_symbol"],
        "pair_mode": pair_sel["pair_mode"],
        "supported_pairs": pair_sel["supported_pairs"],
        "preferred_buy_dex": str(user_settings.get("preferred_buy_dex") or ""),
        "preferred_sell_dex": str(user_settings.get("preferred_sell_dex") or ""),
        "supported_dexes": list(chain_info.get("dexes") or config.SUPPORTED_DEXES),
        "rpc_url": str(user_settings.get("rpc_url", chain_info.get("rpc_url", config.RPC_URL))),
        "chain_id": cid,
        "chain": chain_info.get("name", getattr(config, "DEFAULT_CHAIN", "arbitrum")),
        "chain_label": chain_info.get("label", "Arbitrum One"),
        "wallet_address": config.to_checksum_address(user_settings.get("wallet_address", "")),
        "contract_address": config.to_checksum_address(resolved_contract),
        "contract_addresses": user_settings.get("contract_addresses", {}),
        "uniswap_v3_adapter_address": config.to_checksum_address(user_settings.get("uniswap_v3_adapter_address") or config.resolve_v3_adapter_address("Uniswap_V3", chain_id=cid) or ""),
        "pancakeswap_v3_adapter_address": config.to_checksum_address(user_settings.get("pancakeswap_v3_adapter_address") or config.resolve_v3_adapter_address("PancakeSwap_V3", chain_id=cid) or ""),
        "camelot_v3_adapter_address": config.to_checksum_address(user_settings.get("camelot_v3_adapter_address") or config.resolve_v3_adapter_address("Camelot_V3", chain_id=cid) or ""),
        "has_private_key": bool(getattr(config, "PRIVATE_KEY", "")),
        "emergency_stop": is_effective_emergency_stop(user_settings, mode=eff_mode) if user_settings else emergency_stop_active(),
    }


def _persist_dotenv_setting(env_key: str, raw_value: str) -> None:
    """Persist an updated setting key to .env outside pytest runs."""
    if "pytest" in sys.modules:
        return
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as ef:
            env_lines = ef.read().splitlines()
        updated_env = False
        new_lines = []
        for line in env_lines:
            if line.strip().startswith(f"{env_key}="):
                new_lines.append(f"{env_key}={raw_value}")
                updated_env = True
            else:
                new_lines.append(line)
        if not updated_env:
            new_lines.append(f"{env_key}={raw_value}")
        with open(env_path, "w", encoding="utf-8") as ef:
            ef.write("\n".join(new_lines) + "\n")
    except Exception:
        pass


@app.route("/api/settings", methods=["GET", "POST"])
@require_user_auth
def settings_api():
    try:
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            # Security: never allow writing or modifying API tokens via settings
            data.pop("api_auth_token", None)
            data.pop("api_token", None)
            data.pop("auth_token", None)

            # Security: Never accept or expose private keys through /api/settings
            if "private_key" in data:
                if data["private_key"] == "":
                    config.PRIVATE_KEY = ""
                    from database import scrub_legacy_private_keys
                    scrub_legacy_private_keys()
                else:
                    return jsonify({
                        "success": False,
                        "message": "Setting or transmitting private keys via API is strictly prohibited. Use client-side non-custodial signing."
                    }), 400

            uid = g.user_id

            if "emergency_stop" in data:
                val = bool(data["emergency_stop"])
                save_bot_setting("emergency_stop", val, user_id=uid)
                if val:
                    save_bot_setting("live_trading_armed", False, user_id=uid)

            if "auto_trade" in data or "auto_trade_enabled" in data:
                val = bool(data["auto_trade"] if "auto_trade" in data else data["auto_trade_enabled"])
                save_bot_setting("auto_trade", val, user_id=uid)
                if val:
                    _wake_auto_trader_event.set()

            if "trading_mode" in data and str(data["trading_mode"]).upper() in {"MOCK", "TESTNET", "LIVE"}:
                val = str(data["trading_mode"]).upper()
                save_bot_setting("trading_mode", val, user_id=uid)

            # Disarming is permitted through settings, but arming requires explicit confirm_live=True
            # or the dedicated /api/trade/arm endpoint.
            if "live_trading_armed" in data:
                val = bool(data["live_trading_armed"])
                if not val:
                    save_bot_setting("live_trading_armed", False, user_id=uid)
                elif val and (data.get("confirm_live") is True or data.get("confirm") is True):
                    user_settings = load_all_bot_settings(user_id=uid)
                    if not is_effective_emergency_stop(user_settings, mode="LIVE"):
                        save_bot_setting("live_trading_armed", True, user_id=uid)

            if "min_profit" in data:
                try:
                    v = float(data["min_profit"])
                    if v >= 0:
                        save_bot_setting("min_profit", v, user_id=uid)
                except (TypeError, ValueError):
                    pass

            if "min_net_profit_pct" in data:
                try:
                    v = float(data["min_net_profit_pct"])
                    if math.isfinite(v) and v >= 0:
                        save_bot_setting("min_net_profit_pct", v, user_id=uid)
                except (TypeError, ValueError):
                    pass

            if "min_pool_liquidity_usd" in data and data["min_pool_liquidity_usd"] is not None:
                try:
                    v = float(data["min_pool_liquidity_usd"])
                    if math.isfinite(v) and v >= 0:
                        save_bot_setting("min_pool_liquidity_usd", v, user_id=uid)
                        with _LIVE_SPREADS_CACHE_LOCK:
                            _LIVE_SPREADS_CACHE.clear()
                except (TypeError, ValueError):
                    pass

            if "low_fee_v3_only" in data and data["low_fee_v3_only"] is not None:
                raw_v3 = data["low_fee_v3_only"]
                parsed_v3 = raw_v3 if isinstance(raw_v3, bool) else str(raw_v3).strip().lower() in ("1", "true", "yes", "on")
                save_bot_setting("low_fee_v3_only", parsed_v3, user_id=uid)
                with _LIVE_SPREADS_CACHE_LOCK:
                    _LIVE_SPREADS_CACHE.clear()

            if any(k in data for k in ("trade_amount", "max_trade_amount", "min_profit", "min_net_profit_pct", "min_pool_liquidity_usd", "low_fee_v3_only")):
                try:
                    import arbitrage as _arb_cache_mod
                    _arb_cache_mod._MARKET_CACHE.clear()
                except Exception:
                    pass
                existing_det = user_auto_trader_details.get(uid)
                if isinstance(existing_det, dict) and existing_det.get("status_code") != "EXECUTING":
                    user_auto_trader_details.pop(uid, None)

            if "min_profit_percent" in data:
                try:
                    v = float(data["min_profit_percent"])
                    if v >= 0:
                        save_bot_setting("min_profit_percent", v, user_id=uid)
                except (TypeError, ValueError):
                    pass

            if "trade_amount" in data:
                try:
                    v = float(data["trade_amount"])
                    if math.isfinite(v) and v > 0:
                        save_bot_setting("trade_amount", v, user_id=uid)
                except (TypeError, ValueError):
                    pass

            if "max_trade_amount" in data and data["max_trade_amount"] is not None:
                try:
                    v = float(data["max_trade_amount"])
                    min_t = float(getattr(config, "MIN_TRADE_AMOUNT", 0.0001))
                    if not math.isfinite(v) or v < min_t:
                        return jsonify({"success": False, "message": f"max_trade_amount must be >= {min_t}."}), 400
                    capped = min(v, float(getattr(config, "MAX_TRADE_AMOUNT", 20.0)))
                    save_bot_setting("max_trade_amount", capped, user_id=uid)
                except (TypeError, ValueError):
                    return jsonify({"success": False, "message": "Invalid max_trade_amount."}), 400

            if "max_daily_loss" in data and data["max_daily_loss"] is not None:
                try:
                    v = float(data["max_daily_loss"])
                    if not math.isfinite(v) or v <= 0:
                        return jsonify({"success": False, "message": "max_daily_loss must be a positive number."}), 400
                    capped = min(v, float(getattr(config, "MAX_DAILY_LOSS_USDT", 10.0)))
                    save_bot_setting("max_daily_loss", capped, user_id=uid)
                except (TypeError, ValueError):
                    return jsonify({"success": False, "message": "Invalid max_daily_loss."}), 400

            if "slippage_pct" in data:
                try:
                    v = float(data["slippage_pct"])
                    if v >= 0:
                        save_bot_setting("slippage_pct", v, user_id=uid)
                except (TypeError, ValueError):
                    pass

            if "max_price_impact_pct" in data:
                try:
                    v = float(data["max_price_impact_pct"])
                    if v > 0:
                        save_bot_setting("max_price_impact_pct", v, user_id=uid)
                except (TypeError, ValueError):
                    pass

            if "max_gas_price_gwei" in data and data["max_gas_price_gwei"] is not None and str(data["max_gas_price_gwei"]).strip() != "":
                try:
                    v = float(data["max_gas_price_gwei"])
                except (TypeError, ValueError):
                    return jsonify({"success": False, "message": "Invalid max_gas_price_gwei: must be a positive number (e.g. 0.5 or 2)."}), 400
                if not math.isfinite(v) or v <= 0:
                    return jsonify({"success": False, "message": "Invalid max_gas_price_gwei: must be greater than 0 Gwei."}), 400
                save_bot_setting("max_gas_price_gwei", v, user_id=uid)
                config.MAX_GAS_PRICE_GWEI = v
                os.environ["MAX_GAS_PRICE_GWEI"] = str(v)
                _persist_dotenv_setting("MAX_GAS_PRICE_GWEI", str(v))
                try:
                    import arbitrage as _arb_mod
                    _arb_mod._MARKET_CACHE.clear()
                except Exception:
                    pass

            if "rpc_url" in data and data["rpc_url"]:
                save_bot_setting("rpc_url", str(data["rpc_url"]).strip(), user_id=uid)

            if "wallet_address" in data:
                raw_wallet = str(data.get("wallet_address") or "").strip()
                if raw_wallet:
                    save_bot_setting("wallet_address", config.to_checksum_address(raw_wallet), user_id=uid)

            if "chain_id" in data:
                try:
                    cid = int(data["chain_id"])
                    if cid in config.CHAIN_REGISTRY:
                        save_bot_setting("chain_id", cid, user_id=uid)
                except (TypeError, ValueError):
                    pass

            if isinstance(data.get("contract_addresses"), dict):
                for k_cid, v_addr in data["contract_addresses"].items():
                    try:
                        parsed_k = int(k_cid)
                        clean_v = config.to_checksum_address(v_addr)
                        if parsed_k in config.CHAIN_REGISTRY and (not clean_v or config.is_valid_ethereum_address(clean_v)):
                            save_user_contract_address(parsed_k, clean_v, user_id=uid)
                    except (TypeError, ValueError):
                        continue

            if "contract_address" in data:
                u_after = load_all_bot_settings(user_id=uid)
                target_cid = int(u_after.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
                clean_contract = config.to_checksum_address(data["contract_address"])
                save_bot_setting("contract_address", clean_contract, user_id=uid)
                save_user_contract_address(target_cid, clean_contract, user_id=uid)

            v3_adapter_specs = (
                ("uniswap_v3_adapter_address", "UNISWAP_V3_ADAPTER_ADDRESS", "Uniswap_V3"),
                ("pancakeswap_v3_adapter_address", "PANCAKESWAP_V3_ADAPTER_ADDRESS", "PancakeSwap_V3"),
                ("camelot_v3_adapter_address", "CAMELOT_V3_ADAPTER_ADDRESS", "Camelot_V3"),
            )
            v3_changed = False
            for low_k, env_k, dex_k in v3_adapter_specs:
                if low_k in data or env_k in data:
                    raw_adapter = str(data[low_k] if low_k in data else data[env_k] or "").strip()
                    if raw_adapter and not config.is_valid_ethereum_address(raw_adapter):
                        return jsonify({"success": False, "message": f"Invalid {env_k}: must be a valid 42-char 0x address."}), 400
                    raw_adapter = config.to_checksum_address(raw_adapter)
                    save_bot_setting(low_k, raw_adapter, user_id=uid)
                    os.environ[env_k] = raw_adapter
                    u_after_v3 = load_all_bot_settings(user_id=uid)
                    target_v3_cid = int(u_after_v3.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
                    for apply_cid in {target_v3_cid, 42161}:
                        v3_map = config.CHAIN_REGISTRY.get(apply_cid, {}).get("v3_protocols") or {}
                        if dex_k in v3_map:
                            v3_map[dex_k]["adapter_address"] = raw_adapter
                            config.CHAIN_REGISTRY[apply_cid]["routers"][dex_k] = raw_adapter or v3_map[dex_k].get("swap_router", "")
                    _persist_dotenv_setting(env_k, raw_adapter)
                    v3_changed = True
            if v3_changed:
                try:
                    import arbitrage as _arb_mod
                    _arb_mod._MARKET_CACHE.clear()
                except Exception:
                    pass

            if "pair_mode" in data and str(data["pair_mode"]).strip().lower() in ("auto", "manual"):
                pm_val = str(data["pair_mode"]).strip().lower()
                save_bot_setting("pair_mode", pm_val, user_id=uid)
                if pm_val == "auto":
                    save_bot_setting("preferred_buy_dex", "", user_id=uid)
                    save_bot_setting("preferred_sell_dex", "", user_id=uid)

            if "symbol" in data and data["symbol"]:
                req_s = str(data["symbol"]).strip()
                if req_s.upper() == "AUTO":
                    save_bot_setting("pair_mode", "auto", user_id=uid)
                    save_bot_setting("preferred_buy_dex", "", user_id=uid)
                    save_bot_setting("preferred_sell_dex", "", user_id=uid)
                elif "/" in req_s:
                    save_bot_setting("symbol", req_s, user_id=uid)
                    if "pair_mode" not in data:
                        save_bot_setting("pair_mode", "manual", user_id=uid)
                    if "buy_dex" not in data:
                        save_bot_setting("preferred_buy_dex", "", user_id=uid)
                    if "sell_dex" not in data:
                        save_bot_setting("preferred_sell_dex", "", user_id=uid)

            if "buy_dex" in data:
                save_bot_setting("preferred_buy_dex", str(data.get("buy_dex") or "").strip(), user_id=uid)
            if "sell_dex" in data:
                save_bot_setting("preferred_sell_dex", str(data.get("sell_dex") or "").strip(), user_id=uid)

            _invalidate_market_and_spread_caches(user_id=uid)

            return jsonify({
                "success": True,
                "message": "DEX settings updated successfully.",
                "settings": current_settings(user_id=uid),
            })

        settings = current_settings(user_id=g.user_id)
        return jsonify({"success": True, "settings": settings})
    except Exception as exc:
        print(f"[DEX App] Error in /api/settings: {exc}", flush=True)
        return jsonify({"success": False, "message": "Failed to process settings request."}), 500


_REVEALABLE_SETTINGS_FIELDS = {
    "rpc_url",
    "wallet_address",
    "contract_address",
    "uniswap_v3_adapter_address",
    "pancakeswap_v3_adapter_address",
    "camelot_v3_adapter_address",
}


@app.route("/api/settings/reveal", methods=["POST"])
@require_user_auth
def settings_reveal_api():
    """Verify the user's login password and reveal a single allowlisted settings field."""
    try:
        data = request.get_json(silent=True) or {}
        field = str(data.get("field") or "").strip()
        password = str(data.get("password") or "")

        if field not in _REVEALABLE_SETTINGS_FIELDS:
            return jsonify({"success": False, "message": "Field is not revealable or unknown."}), 400
        if not password:
            return jsonify({"success": False, "message": "Login password is required."}), 400

        user = database.get_user_by_id(g.user_id)
        if not user or not user.get("username"):
            return jsonify({"success": False, "message": "Unauthorized."}), 401

        verified_user = authenticate_user(str(user["username"]), password)
        if not verified_user or int(verified_user.get("id") or 0) != int(g.user_id):
            return jsonify({"success": False, "message": "Invalid login password."}), 401

        settings = current_settings(user_id=g.user_id)
        return jsonify({
            "success": True,
            "field": field,
            "value": str(settings.get(field) or ""),
        })
    except Exception as exc:
        print(f"[DEX App] Error in /api/settings/reveal: {exc}", flush=True)
        return jsonify({"success": False, "message": "Failed to verify password."}), 500


@app.route("/api/notifications/test-email", methods=["POST"])
@require_user_auth
def notifications_test_email_api():
    """Send an immediate Gmail SMTP test trade alert and report delivery/error feedback."""
    try:
        uid = g.user_id
        user_settings = load_all_bot_settings(user_id=uid)
        req = request.get_json(silent=True) or {}
        chain_id = int(req.get("chain_id") or user_settings.get("chain_id") or getattr(config, "CHAIN_ID", 42161))
        sample_trade = {
            "status": "TEST",
            "chain_id": chain_id,
            "token_pair": str(req.get("token_pair") or user_settings.get("symbol") or "WETH/USDC"),
            "buy_dex": str(req.get("buy_dex") or "Uniswap_V3"),
            "sell_dex": str(req.get("sell_dex") or "PancakeSwap_V3"),
            "amount_in": float(req.get("amount_in") or user_settings.get("trade_amount") or 5.0),
            "spread_pct": float(req.get("spread_pct") if req.get("spread_pct") is not None else 0.42),
            "gas_cost_usdt": float(req.get("gas_cost_usdt") if req.get("gas_cost_usdt") is not None else 0.0095),
            "net_profit": float(req.get("net_profit") if req.get("net_profit") is not None else 0.0115),
            "tx_hash": str(req.get("tx_hash") or ("0x" + "a" * 64)),
        }
        email_cfg = get_email_config()
        res = send_trade_email_sync(sample_trade, force=True, is_test=True)
        status_code = 200 if res.get("success") else 400
        return jsonify({
            **res,
            "enabled": bool(email_cfg.get("enabled", False)),
        }), status_code
    except Exception as exc:
        return jsonify({"success": False, "message": f"Test email error: {str(exc)}"}), 500


@app.route("/api/chain/switch", methods=["POST"])
@require_user_auth
def switch_chain_api():
    """Switch active blockchain network for authenticated user."""
    try:
        uid = g.user_id
        req_data = request.get_json(silent=True) or {}
        try:
            chain_id = int(req_data.get("chain_id", 11155111))
        except (ValueError, TypeError):
            return jsonify({
                "success": False,
                "message": "Invalid chain ID. Must be an integer."
            }), 400

        if chain_id not in config.CHAIN_REGISTRY:
            return jsonify({
                "success": False,
                "message": f"Unsupported chain ID: {chain_id}. Supported chains: {list(config.CHAIN_REGISTRY.keys())}"
            }), 400

        chain_info = config.CHAIN_REGISTRY[chain_id]
        prev_settings = load_all_bot_settings(user_id=uid)
        save_bot_setting("chain_id", chain_id, user_id=uid)
        save_bot_setting("rpc_url", chain_info["rpc_url"], user_id=uid)
        supported_pairs = _get_chain_supported_pairs(chain_id)
        prev_sym = str(prev_settings.get("symbol") or "").strip()
        chain_default_sym = str(chain_info.get("default_symbol") or getattr(config, "SYMBOL", "WETH/USDT"))
        if not prev_sym or (supported_pairs and prev_sym not in supported_pairs):
            save_bot_setting("symbol", chain_default_sym, user_id=uid)
        save_bot_setting("pair_mode", "auto" if chain_id == 42161 else "manual", user_id=uid)
        save_bot_setting("preferred_buy_dex", "", user_id=uid)
        save_bot_setting("preferred_sell_dex", "", user_id=uid)
        user_settings_now = load_all_bot_settings(user_id=uid)
        resolved_contract = resolve_user_contract_address(user_settings_now, chain_id)
        save_bot_setting("contract_address", resolved_contract, user_id=uid)
        user_execution_statuses[uid] = get_engine_status(chain_id, user_id=uid)
        _invalidate_market_and_spread_caches(user_id=uid)
        pair_sel_after = _resolve_pair_selection(chain_id, user_settings_now)

        return jsonify({
            "success": True,
            "message": f"Switched to {chain_info['label']}",
            "chain": chain_info,
            "chain_id": chain_id,
            "contract_address": resolved_contract,
            "symbol": pair_sel_after["active_symbol"],
            "pair_mode": pair_sel_after["pair_mode"],
            "supported_pairs": supported_pairs,
        })
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


@app.route("/api/chains", methods=["GET"])
def get_chains_api():
    """Return available chains registry and currently active chain."""
    return jsonify({
        "success": True,
        "active_chain_id": config.CHAIN_ID,
        "active_chain": config.DEFAULT_CHAIN,
        "chains": config.CHAIN_REGISTRY,
    })


@app.route("/api/auto-trade", methods=["GET", "POST"])
@require_user_auth
def auto_trade_api():
    """Get or toggle per-user automatic background trade execution."""
    uid = g.user_id
    user_settings = load_all_bot_settings(user_id=uid)
    active_cid = int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
    if request.method == "GET":
        status_payload = build_user_auto_trader_status(uid, chain_id=active_cid)
        return jsonify({
            "success": True,
            **status_payload,
            "settings": current_settings(user_id=uid),
            "server_time_utc": utc_now_iso(),
            "server_timestamp_ms": utc_now_ms(),
        })

    req_data = request.get_json(silent=True) or {}
    if "enabled" in req_data:
        new_val = bool(req_data["enabled"])
    elif "auto_trade" in req_data:
        new_val = bool(req_data["auto_trade"])
    elif "auto_trade_enabled" in req_data:
        new_val = bool(req_data["auto_trade_enabled"])
    else:
        new_val = not bool(user_settings.get("auto_trade", False))

    save_bot_setting("auto_trade", new_val, user_id=uid)
    if new_val:
        if user_settings.get("chain_id") is None:
            save_bot_setting("chain_id", active_cid, user_id=uid)
        if not str(user_settings.get("symbol") or "").strip():
            default_sym = str(config.CHAIN_REGISTRY.get(active_cid, {}).get("default_symbol") or getattr(config, "SYMBOL", "WETH/USDC"))
            save_bot_setting("symbol", default_sym, user_id=uid)
        if "pytest" not in sys.modules:
            start_background_auto_trader()
        _wake_auto_trader_event.set()
    _invalidate_market_and_spread_caches(user_id=uid)
    exec_status = get_engine_status(chain_id=active_cid, user_id=uid)
    init_code, init_reason = _derive_auto_status_code(exec_status)
    if not new_val:
        init_code, init_reason = "STANDBY", "Auto-Trade OFF"
    _set_auto_trader_status(uid, exec_status, init_code, init_reason)
    auto_status_payload = build_user_auto_trader_status(uid, chain_id=active_cid)
    return jsonify({
        "success": True,
        "auto_trade": new_val,
        "auto_trade_enabled": new_val,
        "execution_status": exec_status,
        "auto_trade_status": auto_status_payload,
        "settings": current_settings(user_id=uid),
        "server_time_utc": utc_now_iso(),
        "server_timestamp_ms": utc_now_ms(),
        "message": "Auto-trade enabled." if new_val else "Auto-trade disabled.",
    })


@app.route("/api/status", methods=["GET"])
@app.route("/api/arbitrage", methods=["GET"])
def auto_trader_status_api():
    """Return live auto-trader status, threshold, balance clamping info, and last skip reason."""
    uid = _resolve_optional_user_id()
    req_cid = request.args.get("chain_id")
    cid_arg = None
    if req_cid:
        try:
            cid_arg = int(req_cid)
        except (TypeError, ValueError):
            cid_arg = None
    status_payload = build_user_auto_trader_status(uid, chain_id=cid_arg)
    last_res = get_user_last_trade_result(uid) if uid else None
    return jsonify({
        "success": True,
        **status_payload,
        "last_execution_result": last_res,
        "server_time_utc": utc_now_iso(),
        "server_timestamp_ms": utc_now_ms(),
    })


@app.route("/api/developer/keys", methods=["GET", "POST"])
@require_user_auth
def developer_keys_api():
    """List or issue platform-generated API keys strictly scoped to the authenticated user."""
    uid = g.user_id
    if request.method == "GET":
        return jsonify({
            "success": True,
            "keys": list_user_api_keys(uid),
            "server_time_utc": utc_now_iso(),
            "server_timestamp_ms": utc_now_ms(),
        })

    req_data = request.get_json(silent=True) or {}
    label = req_data.get("label") or "Default API Key"
    scopes = req_data.get("scopes") or "read,trade"
    try:
        issued = issue_user_api_key(uid, label=label, scopes=scopes)
        return jsonify({
            "success": True,
            "key": issued,
            "server_time_utc": utc_now_iso(),
            "server_timestamp_ms": utc_now_ms(),
            "message": "Platform API key created. Copy it now; it will only be displayed once.",
        }), 201
    except ValueError as err:
        return jsonify({"success": False, "message": str(err)}), 400


@app.route("/api/developer/keys/<int:key_id>", methods=["DELETE"])
@require_user_auth
def revoke_developer_key_api(key_id: int):
    """Revoke a platform API key owned by the authenticated user."""
    uid = g.user_id
    revoked = revoke_user_api_key(uid, key_id)
    if not revoked:
        return jsonify({"success": False, "message": "API key not found or already revoked."}), 404
    return jsonify({
        "success": True,
        "revoked_key_id": key_id,
        "server_time_utc": utc_now_iso(),
        "server_timestamp_ms": utc_now_ms(),
        "message": "API key revoked.",
    })


@app.route("/api/admin/users/<int:user_id>/keys", methods=["POST"])
@require_user_auth
def admin_issue_user_key_api(user_id: int):
    """Admin-only endpoint to provision a platform API key for a specific user account."""
    role = str((g.current_user or {}).get("role", "")).upper()
    if role != "ADMIN":
        return jsonify({"success": False, "message": "Forbidden: Admin role required."}), 403
    req_data = request.get_json(silent=True) or {}
    label = req_data.get("label") or "Admin Provisioned Key"
    scopes = req_data.get("scopes") or "read,trade"
    try:
        issued = issue_user_api_key(user_id, label=label, scopes=scopes)
        return jsonify({
            "success": True,
            "key": issued,
            "server_time_utc": utc_now_iso(),
            "server_timestamp_ms": utc_now_ms(),
        }), 201
    except ValueError as err:
        return jsonify({"success": False, "message": str(err)}), 404


@app.route("/api/emergency-stop", methods=["GET", "POST"])
@require_user_auth
def emergency_stop_api():
    uid = g.user_id
    user_settings = load_all_bot_settings(user_id=uid)
    global_mode = str(getattr(config, "TRADING_MODE", "MOCK")).upper()
    user_mode = str(user_settings.get("trading_mode", "MOCK")).upper()
    eff_mode = user_mode if user_mode in ("MOCK", "TESTNET", "LIVE") else global_mode
    curr_emerg = is_effective_emergency_stop(user_settings, mode=eff_mode)
    if request.method == "POST":
        req_data = request.get_json(silent=True) or {}
        if "active" in req_data:
            new_val = bool(req_data["active"])
        else:
            new_val = not bool(user_settings.get("emergency_stop", True))
        save_bot_setting("emergency_stop", new_val, user_id=uid)
        if new_val:
            save_bot_setting("live_trading_armed", False, user_id=uid)
        user_settings = load_all_bot_settings(user_id=uid)
        user_mode = str(user_settings.get("trading_mode", "MOCK")).upper()
        eff_mode = user_mode if user_mode in ("MOCK", "TESTNET", "LIVE") else global_mode
        curr_emerg = is_effective_emergency_stop(user_settings, mode=eff_mode)

    is_armed = bool(user_settings.get("live_trading_armed", False)) if not curr_emerg else False
    return jsonify({
        "success": True,
        "emergency_stop": curr_emerg,
        "live_trading_armed": is_armed,
        "message": "Emergency stop is active; trading is blocked." if curr_emerg else "Emergency stop is deactivated.",
    })


@app.route("/api/trade/arm", methods=["GET", "POST"])
@app.route("/api/live/arm", methods=["GET", "POST"])
@app.route("/api/arm-live", methods=["GET", "POST"])
@require_user_auth
def arm_live_trading_api():
    """Explicit arming action for LIVE trading strictly scoped to authenticated user."""
    uid = g.user_id
    user_settings = load_all_bot_settings(user_id=uid)
    global_mode = str(getattr(config, "TRADING_MODE", "MOCK")).upper()
    user_mode = str(user_settings.get("trading_mode", "MOCK")).upper()
    curr_mode = user_mode if user_mode in ("MOCK", "TESTNET", "LIVE") else global_mode
    curr_emerg = is_effective_emergency_stop(user_settings, mode="LIVE")
    curr_armed = bool(user_settings.get("live_trading_armed", False))

    if request.method == "GET":
        return jsonify({
            "success": True,
            "trading_mode": curr_mode,
            "live_trading_armed": curr_armed,
            "emergency_stop": curr_emerg,
        })

    req_data = request.get_json(silent=True) or {}
    arm_requested = req_data.get("arm", req_data.get("armed", True))
    if isinstance(arm_requested, str):
        arm_requested = arm_requested.lower() in ("true", "1", "yes")
    else:
        arm_requested = bool(arm_requested)

    if not arm_requested:
        save_bot_setting("live_trading_armed", False, user_id=uid)
        return jsonify({
            "success": True,
            "status": "DISARMED",
            "live_trading_armed": False,
            "message": "Live trading has been safely disarmed."
        })

    # Cannot arm while emergency stop is active
    if curr_emerg:
        save_bot_setting("live_trading_armed", False, user_id=uid)
        return jsonify({
            "success": False,
            "status": "BLOCKED_EMERGENCY_STOP",
            "message": "Cannot arm live trading while Emergency Stop is active."
        }), 400

    # Explicit confirmation value required
    confirm_live = req_data.get("confirm_live") or req_data.get("confirm")
    is_confirmed = (confirm_live is True) or (isinstance(confirm_live, str) and confirm_live.lower() in ("true", "1", "yes"))
    if not is_confirmed:
        return jsonify({
            "success": False,
            "status": "CONFIRMATION_REQUIRED",
            "message": "Explicit confirmation required: 'confirm_live=true' must be provided to arm live trading."
        }), 400

    save_bot_setting("live_trading_armed", True, user_id=uid)
    return jsonify({
        "success": True,
        "status": "ARMED",
        "live_trading_armed": True,
        "trading_mode": curr_mode,
        "message": "Live trading is now ARMED. Real on-chain transactions are enabled."
    })


# =====================================================
# TRADES AUDIT LOG API
# =====================================================

@app.route("/api/trades", methods=["GET"])
@require_user_auth
def trades_api():
    uid = g.user_id
    user_settings = load_all_bot_settings(user_id=uid)
    mode_filter = request.args.get("mode")
    if not mode_filter:
        mode_filter = str(user_settings.get("trading_mode", "LIVE"))
    trades = get_all_trades(user_id=uid, mode=mode_filter if mode_filter != "ALL" else None)
    return jsonify({
        "success": True,
        "trades": trades,
        "mode_filter": mode_filter,
        "server_time_utc": utc_now_iso(),
        "server_timestamp_ms": utc_now_ms(),
    })


@app.route("/api/trades/clear", methods=["POST"])
@app.route("/api/clear-trades", methods=["POST"])
@require_user_auth
def clear_trades_api():
    uid = g.user_id
    delete_all_trades(user_id=uid)
    user_execution_audit_logs[uid] = []
    clear_user_pending_signature_cache(uid)
    return jsonify({
        "success": True,
        "message": "DEX trade history cleared successfully.",
    })


# =====================================================
# LIVE VERIFICATION & HEALTH API
# =====================================================

@app.route("/api/live-verification", methods=["GET"])
def live_verification_status_route():
    return jsonify(get_live_verification_status())


@app.route("/api/live-verification/run", methods=["POST"])
@require_user_auth
def live_verification_run_route():
    data = request.get_json(silent=True) or {}
    explicit = data.get("explicit_confirmation", False) or data.get("confirm_live_money", False)
    res = run_live_verification(
        buy_dex=data.get("buy_dex", "Uniswap_V2"),
        sell_dex=data.get("sell_dex", "SushiSwap_V2"),
        amount=float(data.get("trade_amount", 100.0)),
        explicit_confirmation=explicit,
        user_id=g.user_id,
    )
    code = 200 if res.get("success") else 400
    return jsonify(res), code


@app.route("/api/pnl", methods=["GET"])
@require_user_auth
def pnl_api():
    try:
        uid = g.user_id
        user_settings = load_all_bot_settings(user_id=uid)
        global_mode = str(getattr(config, "TRADING_MODE", "MOCK")).upper()
        user_mode = str(user_settings.get("trading_mode") or "").upper()
        effective_mode = user_mode if user_mode in ("MOCK", "TESTNET", "LIVE") else global_mode
        mode_param = request.args.get("mode") or effective_mode
        pnl = get_live_pnl_summary(mode=mode_param if mode_param != "ALL" else None, user_id=uid)
        uptime = max(0, int(time.time() - SERVER_STARTED_AT))
        pnl["uptime_seconds"] = uptime
        pnl["uptime_text"] = f"{uptime // 3600}h {(uptime % 3600) // 60}m {uptime % 60}s"
        active_cid = int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
        engine_status = get_engine_status(chain_id=active_cid, user_id=uid)
        pnl["engine_status"] = engine_status
        pnl["last_execution_status"] = get_user_execution_status(uid, chain_id=active_cid)
        pnl["mode"] = mode_param
        return jsonify({"success": True, **pnl})
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


def _build_unified_quote_payload(
    chain_id: int,
    trade_amount: float,
    symbol: Optional[str] = None,
    buy_dex: str = "",
    sell_dex: str = "",
    uid: Optional[int] = None,
    user_settings: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Compute a unified trade-size-aware quote payload shared by Heatmap and /arbitrage Execution Plan."""
    user_settings = user_settings or {}
    pair_sel = _resolve_pair_selection(chain_id, user_settings, requested_symbol=symbol)
    eff_mode = str(user_settings.get("trading_mode", getattr(config, "TRADING_MODE", "MOCK"))).upper()
    market = analyze_market(
        custom_amount=trade_amount,
        chain_id=chain_id,
        user_id=uid,
        symbol=pair_sel["analyze_symbol"],
        trading_mode=eff_mode,
        scan_all_pairs=pair_sel["scan_all_pairs"],
    )
    if not market:
        return None
    eff_buy = str(buy_dex or "").strip()
    eff_sell = str(sell_dex or "").strip()
    if not (eff_buy and eff_sell) and pair_sel["pair_mode"] == "manual":
        if not symbol or str(user_settings.get("symbol") or "").strip() == pair_sel["active_symbol"]:
            eff_buy = str(user_settings.get("preferred_buy_dex") or "").strip()
            eff_sell = str(user_settings.get("preferred_sell_dex") or "").strip()
    if eff_buy and eff_sell:
        _apply_preferred_route(market, buy_dex=eff_buy, sell_dex=eff_sell, symbol=pair_sel["active_symbol"])
    best = dict(market.get("best_route") or {})
    default_fee = float(getattr(config, "DEX_PROTOCOL_FEE_PCT", 0.30))
    buy_fee_pct = float(best.get("buy_fee_pct") if best.get("buy_fee_pct") is not None else default_fee)
    sell_fee_pct = float(best.get("sell_fee_pct") if best.get("sell_fee_pct") is not None else default_fee)
    amt_val = float(best.get("amount_in") or trade_amount)
    dex_fees_val = float(best.get("dex_fees_usdt")) if best.get("dex_fees_usdt") is not None else round(amt_val * ((buy_fee_pct + sell_fee_pct) / 100.0), 4)
    gas_val = float(best.get("gas_cost_usdt", market.get("gas_cost_usdt", 0.0)))
    dyn_min_profit = compute_required_net_profit_usdt(
        amt_val,
        user_settings=user_settings,
        trading_mode=eff_mode,
    )
    min_profit_pct_val = config.get_min_net_profit_pct(user_settings)
    break_even_pct_val = round(((dex_fees_val + gas_val + dyn_min_profit) / max(amt_val, 1e-6)) * 100.0, 4)
    active_pair = str(best.get("token_pair") or market.get("token_pair") or pair_sel["active_symbol"])
    if uid and pair_sel["pair_mode"] == "auto" and active_pair and str(user_settings.get("symbol") or "").strip() != active_pair:
        save_bot_setting("symbol", active_pair, user_id=uid)
    return {
        "success": True,
        "chain_id": chain_id,
        "symbol": active_pair,
        "pair": active_pair,
        "base_symbol": (active_pair.split("/")[0].strip().upper() if "/" in str(active_pair) else "WETH"),
        "quote_symbol": _resolve_active_quote_token(active_pair),
        "funding_token": _resolve_active_quote_token(active_pair),
        "configured_symbol": pair_sel["active_symbol"],
        "pair_mode": pair_sel["pair_mode"],
        "trade_amount": amt_val,
        "amount_in": amt_val,
        "buy_dex": best.get("buy_dex", market.get("buy_dex", "")),
        "sell_dex": best.get("sell_dex", market.get("sell_dex", "")),
        "buy_price": float(best.get("buy_price", market.get("buy_price", 0.0))),
        "sell_price": float(best.get("sell_price", market.get("sell_price", 0.0))),
        "spread_usdt": float(best.get("spread_usdt", market.get("spread", 0.0))),
        "spread_pct": float(best.get("spread_pct", market.get("spread_pct", 0.0))),
        "break_even_pct": break_even_pct_val,
        "required_spread_pct": break_even_pct_val,
        "gross_return_usdt": float(best.get("gross_return_usdt", amt_val)),
        "gross_profit_usdt": float(best.get("gross_profit_usdt", 0.0)),
        "gas_cost_usdt": gas_val,
        "gas_price_gwei": float(best.get("gas_price_gwei", market.get("gas_price_gwei", 0.0))),
        "dex_fees_usdt": round(dex_fees_val, 4),
        "buy_fee_pct": round(buy_fee_pct, 4),
        "sell_fee_pct": round(sell_fee_pct, 4),
        "buy_fee_tier_bps": int(best.get("buy_fee_tier_bps") or round(buy_fee_pct * 100)),
        "sell_fee_tier_bps": int(best.get("sell_fee_tier_bps") or round(sell_fee_pct * 100)),
        "net_profit_usdt": float(best.get("net_profit_usdt", market.get("net_profit", 0.0))),
        "required_net_profit_usdt": round(dyn_min_profit, 6),
        "min_net_profit_pct": min_profit_pct_val,
        "net_profit_percent": float(best.get("net_profit_percent", market.get("net_profit_percent", 0.0))),
        "max_price_impact_pct": float(best.get("max_price_impact_pct", market.get("price_impact", 0.0))),
        "execution_status": str(best.get("execution_status") or "EXECUTABLE"),
        "is_profitable": bool(best.get("is_profitable", market.get("is_profitable", False))),
        "is_v3_route": bool(best.get("is_v3_route", False)),
        "trading_mode": eff_mode,
        "gas_mode": best.get("gas_mode", market.get("gas_mode", "MOCK_SIMULATION")),
        "source": best.get("source", market.get("source", "simulated-pool")),
        "is_simulated": bool(best.get("is_simulated", market.get("is_simulated", True))),
        "slippage_pct": float(user_settings.get("slippage_pct", getattr(config, "SLIPPAGE_PCT", 0.50))),
        "best_route": best,
        "top_opportunities": market.get("top_opportunities") or [],
        "dex_prices": market.get("dex_prices") or {},
        "timestamp": utc_now_ms(),
        "timestamp_utc": utc_now_iso(),
    }


@app.route("/api/quote", methods=["GET", "POST"])
@app.route("/api/arbitrage/quote", methods=["GET", "POST"])
def unified_arbitrage_quote_api():
    """Unified trade-sized quote endpoint used by both Dashboard Heatmap and /arbitrage Execution Plan."""
    try:
        uid = _resolve_optional_user_id()
        user_settings = load_all_bot_settings(user_id=uid) if uid else {}
        body = request.get_json(silent=True) or {} if request.method == "POST" else {}
        req_chain = request.args.get("chain_id") or body.get("chain_id")
        try:
            active_cid = int(req_chain) if req_chain is not None else int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
        except (TypeError, ValueError):
            active_cid = int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
        if active_cid not in config.CHAIN_REGISTRY:
            active_cid = int(getattr(config, "CHAIN_ID", 42161))

        raw_amt = request.args.get("amount") or request.args.get("trade_amount") or body.get("trade_amount") or body.get("amount")
        try:
            trade_amount = float(raw_amt) if raw_amt is not None and str(raw_amt).strip() != "" else float(user_settings.get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0)))
        except (TypeError, ValueError):
            trade_amount = float(user_settings.get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0)))
        trade_amount = max(float(getattr(config, "MIN_TRADE_AMOUNT", 0.0001)), min(trade_amount, float(getattr(config, "MAX_TRADE_AMOUNT", 20.0))))

        req_sym = str(request.args.get("symbol") or request.args.get("pair") or body.get("symbol") or body.get("pair") or "").strip() or None
        req_buy = str(request.args.get("buy_dex") or body.get("buy_dex") or "").strip()
        req_sell = str(request.args.get("sell_dex") or body.get("sell_dex") or "").strip()

        payload = _build_unified_quote_payload(
            chain_id=active_cid,
            trade_amount=trade_amount,
            symbol=req_sym,
            buy_dex=req_buy,
            sell_dex=req_sell,
            uid=uid,
            user_settings=user_settings,
        )
        if not payload:
            return jsonify({"success": False, "message": "Unable to calculate live quote across active DEX pools."}), 503
        return jsonify(payload)
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


@app.route("/api/market/all-pairs", methods=["GET"])
def all_pairs_api():
    """Scan all liquid pairs on the active blockchain using exact trade-size evaluation."""
    try:
        uid = _resolve_optional_user_id()
        user_settings = load_all_bot_settings(user_id=uid) if uid else {}
        client_chain_id = request.args.get("chain_id")
        if client_chain_id and int(client_chain_id) in config.CHAIN_REGISTRY:
            active_chain_id = int(client_chain_id)
        elif user_settings.get("chain_id") and int(user_settings.get("chain_id")) in config.CHAIN_REGISTRY:
            active_chain_id = int(user_settings.get("chain_id"))
        else:
            active_chain_id = getattr(config, "CHAIN_ID", 42161)
        chain_info = config.CHAIN_REGISTRY.get(active_chain_id, {})
        tokens = chain_info.get("tokens", {})
        target_pairs = list(chain_info.get("supported_pairs") or chain_info.get("pairs") or ["WETH/USDT", "WETH/USDC"])
        for extra_p in chain_info.get("pairs", []):
            if extra_p not in target_pairs:
                target_pairs.append(extra_p)

        pair_sel = _resolve_pair_selection(active_chain_id, user_settings)
        active_pair = pair_sel["active_symbol"]
        pair_mode = pair_sel["pair_mode"]
        req_amt_raw = request.args.get("trade_amount") or request.args.get("amount")
        try:
            scan_amt = (
                float(req_amt_raw)
                if req_amt_raw is not None and str(req_amt_raw).strip() != ""
                else float(user_settings.get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0)))
            )
        except (TypeError, ValueError):
            scan_amt = float(user_settings.get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0)))
        scan_amt = max(float(getattr(config, "MIN_TRADE_AMOUNT", 0.0001)), scan_amt)
        scan_mode = str(user_settings.get("trading_mode", getattr(config, "TRADING_MODE", "MOCK"))).upper() if user_settings else str(getattr(config, "TRADING_MODE", "MOCK")).upper()
        global_mode = str(getattr(config, "TRADING_MODE", "MOCK")).upper()
        pref_buy = str(user_settings.get("preferred_buy_dex") or "").strip() if pair_mode == "manual" else ""
        pref_sell = str(user_settings.get("preferred_sell_dex") or "").strip() if pair_mode == "manual" else ""

        from dex_engine import fetch_all_quotes_multicall3, get_all_dex_quotes
        from arbitrage import _evaluate_single_pair, opp_net_profit_rank_key
        mc_by_pair = None
        if "Mock" not in type(get_all_dex_quotes).__name__:
            try:
                mc_by_pair = fetch_all_quotes_multicall3(scan_amt, chain_id=active_chain_id, trading_mode=scan_mode, pairs=target_pairs)
            except Exception:
                mc_by_pair = None

        results = []
        best_overall = None
        best_rank_key = None

        def _scan_one_pair(pair_str):
            parts = pair_str.split("/")
            if len(parts) != 2:
                return None
            base_sym, quote_sym = parts[0], parts[1]
            if base_sym not in tokens or quote_sym not in tokens:
                return None
            try:
                prefetched = mc_by_pair.get(pair_str) if isinstance(mc_by_pair, dict) else None
                pair_eval = _evaluate_single_pair(
                    base_sym=base_sym,
                    quote_sym=quote_sym,
                    active_symbol=pair_str,
                    trade_amount=scan_amt,
                    chain_id_val=active_chain_id,
                    chain_name_val=chain_info.get("name", "arbitrum"),
                    chain_label_val=chain_info.get("label", "Arbitrum One"),
                    mode=scan_mode,
                    global_mode=global_mode,
                    pre_fetched_quotes=prefetched,
                    user_settings=user_settings,
                )
                if not pair_eval or not pair_eval.get("best_route"):
                    return None
                if pair_str == active_pair and pref_buy and pref_sell:
                    _apply_preferred_route(pair_eval, buy_dex=pref_buy, sell_dex=pref_sell, symbol=pair_str)
                br = pair_eval["best_route"]
                buy_p = float(br.get("buy_price", 0.0))
                sell_p = float(br.get("sell_price", 0.0))
                spread_val = float(br.get("spread_usdt", sell_p - buy_p))
                spread_pct = float(br.get("spread_pct", (spread_val / buy_p * 100.0) if buy_p > 0 else 0.0))
                price_dec = 4 if (buy_p < 10.0 and sell_p < 10.0) else 2
                default_fee = float(getattr(config, "DEX_PROTOCOL_FEE_PCT", 0.30))
                buy_fee = float(br.get("buy_fee_pct") if br.get("buy_fee_pct") is not None else default_fee)
                sell_fee = float(br.get("sell_fee_pct") if br.get("sell_fee_pct") is not None else default_fee)
                return {
                    "pair": pair_str,
                    "chain_id": active_chain_id,
                    "chain_name": chain_info.get("name", "arbitrum"),
                    "base": base_sym,
                    "quote": quote_sym,
                    "trade_amount": scan_amt,
                    "buy_dex": br.get("buy_dex", ""),
                    "sell_dex": br.get("sell_dex", ""),
                    "buy_price": round(buy_p, price_dec),
                    "sell_price": round(sell_p, price_dec),
                    "spread_val": round(spread_val, price_dec),
                    "spread_pct": round(spread_pct, 3 if abs(spread_pct) < 1.0 else 2),
                    "gross_return_usdt": float(br.get("gross_return_usdt", scan_amt)),
                    "gas_cost_usdt": float(br.get("gas_cost_usdt", 0.0)),
                    "dex_fees_usdt": float(br.get("dex_fees_usdt", round(scan_amt * ((buy_fee + sell_fee) / 100.0), 4))),
                    "buy_fee_pct": round(buy_fee, 4),
                    "sell_fee_pct": round(sell_fee, 4),
                    "net_profit_usdt": float(br.get("net_profit_usdt", 0.0)),
                    "net_profit_percent": float(br.get("net_profit_percent", 0.0)),
                    "max_price_impact_pct": float(br.get("max_price_impact_pct", 0.0)),
                    "execution_status": str(br.get("execution_status") or "EXECUTABLE"),
                    "unrealistic_spread_guard": bool(br.get("unrealistic_spread_guard", False)),
                    "is_illiquid": bool(br.get("is_illiquid", False)),
                    "no_v3_route": bool(br.get("no_v3_route", False)),
                    "is_profitable": bool(br.get("is_profitable", False)),
                    "source": br.get("source", pair_eval.get("source", "simulated-pool")),
                    "dex_count": len(pair_eval.get("prices") or {}),
                    "is_active": False,
                }
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=min(max(len(target_pairs), 1), 4)) as executor:
            scanned = list(executor.map(_scan_one_pair, target_pairs))

        for pair_res in scanned:
            if not pair_res or pair_res.get("no_v3_route"):
                continue
            results.append(pair_res)
            is_exec_row = 1 if (pair_res.get("execution_status", "EXECUTABLE") == "EXECUTABLE" and not pair_res.get("unrealistic_spread_guard") and not pair_res.get("is_illiquid")) else 0
            rank_k = (is_exec_row,) + opp_net_profit_rank_key(pair_res)
            if best_rank_key is None or rank_k > best_rank_key:
                best_rank_key = rank_k
                best_overall = pair_res

        effective_active_pair = (best_overall["pair"] if (pair_mode == "auto" and best_overall) else active_pair)
        if uid and pair_mode == "auto" and best_overall and str(user_settings.get("symbol") or "").strip() != effective_active_pair:
            save_bot_setting("symbol", effective_active_pair, user_id=uid)

        for pair_res in results:
            pair_res["is_active"] = (pair_res["pair"] == effective_active_pair)

        return jsonify({
            "success": True,
            "chain_id": active_chain_id,
            "chain_name": chain_info.get("name", "arbitrum"),
            "chain_label": chain_info.get("label", "Arbitrum One"),
            "active_symbol": effective_active_pair,
            "pair_mode": pair_mode,
            "best_buy_dex": best_overall.get("buy_dex", "") if best_overall else "",
            "best_sell_dex": best_overall.get("sell_dex", "") if best_overall else "",
            "trade_amount": scan_amt,
            "pairs": results,
            "best_pair": best_overall,
            "timestamp": time.time() * 1000
        })
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


_LIVE_SPREADS_PAIRS = (
    "ARB/USDC",
    "WETH/USDC",
    "WETH/USDT",
    "USDC/USDT",
    "GMX/USDC",
    "PENDLE/USDC",
)
_LIVE_SPREADS_CACHE: Dict[Tuple[int, float, int], Dict[str, Any]] = {}
_LIVE_SPREADS_CACHE_LOCK = threading.Lock()
_LIVE_SPREADS_CACHE_TTL_SEC = 1.5
_LIVE_SPREADS_INFLIGHT_LOCK = threading.Lock()
_LIVE_SPREADS_INFLIGHT_KEYS: Dict[Tuple[int, float, int], threading.Lock] = {}


def _get_live_spreads_inflight_lock(cache_key: Tuple[int, float, int]) -> threading.Lock:
    with _LIVE_SPREADS_INFLIGHT_LOCK:
        lk = _LIVE_SPREADS_INFLIGHT_KEYS.get(cache_key)
        if lk is None:
            lk = threading.Lock()
            _LIVE_SPREADS_INFLIGHT_KEYS[cache_key] = lk
        return lk


def _get_all_chain_pairs(chain_id: int = 42161) -> Tuple[str, ...]:
    """Return all configured pairs for chain_id (all 9 Arbitrum pairs on 42161)."""
    reg_pairs = config.CHAIN_REGISTRY.get(int(chain_id), {}).get("pairs")
    if isinstance(reg_pairs, (list, tuple)) and len(reg_pairs) > 0:
        return tuple(str(p) for p in reg_pairs if isinstance(p, str) and "/" in p)
    return _LIVE_SPREADS_PAIRS


def _compute_live_spread_rows(
    target_cid: int = 42161,
    scan_amt: float = 5.0,
    uid: Optional[int] = None,
    pairs: Optional[List[str]] = None,
) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]], float]:
    """Evaluate Arbitrum pairs and return (rows, best_row, live_min_profit)."""
    target_pairs = tuple(pairs) if pairs else _LIVE_SPREADS_PAIRS
    import arbitrage as _arbitrage_mod
    analyze_fn = _arbitrage_mod.analyze_market if _arbitrage_mod.analyze_market is not analyze_market else analyze_market
    spread_user_settings = load_all_bot_settings(user_id=uid) if uid else None
    live_min_profit = compute_required_net_profit_usdt(
        scan_amt,
        min_profit_pct=config.get_min_net_profit_pct(spread_user_settings),
        trading_mode="LIVE",
    )
    min_pool_liq_usd = config.get_min_pool_liquidity_usd(spread_user_settings)
    low_fee_v3_only = config.get_low_fee_v3_only(spread_user_settings)
    chain_has_v3 = len(config.CHAIN_REGISTRY.get(target_cid, {}).get("v3_protocols") or {}) >= 2
    default_fee_pct = float(getattr(config, "DEX_PROTOCOL_FEE_PCT", 0.30))
    use_prefetched_mc3 = (
        analyze_fn is analyze_market
        and "Mock" not in type(_arbitrage_mod.get_all_dex_quotes).__name__
    )
    prefetched_mc3_by_pair: Optional[Dict[str, Dict[str, Any]]] = None
    if use_prefetched_mc3:
        try:
            import dex_engine as _dex_engine_mod
            prefetched_mc3_by_pair = _dex_engine_mod.fetch_all_quotes_multicall3(
                scan_amt,
                chain_id=target_cid,
                trading_mode="LIVE",
                pairs=list(target_pairs),
                include_v2=not (low_fee_v3_only and chain_has_v3),
            )
        except Exception:
            prefetched_mc3_by_pair = None

    def _eval_spread_pair(pair_str: str) -> Dict[str, Any]:
        try:
            if analyze_fn is analyze_market:
                pf_q = prefetched_mc3_by_pair.get(pair_str) if isinstance(prefetched_mc3_by_pair, dict) else None
                mkt = analyze_fn(
                    custom_amount=scan_amt,
                    chain_id=target_cid,
                    user_id=uid,
                    symbol=pair_str,
                    trading_mode="LIVE",
                    scan_all_pairs=False,
                    pre_fetched_quotes=pf_q,
                    skip_alt_pair_enrich=True,
                )
            else:
                mkt = analyze_fn(
                    custom_amount=scan_amt,
                    chain_id=target_cid,
                    user_id=uid,
                    symbol=pair_str,
                    trading_mode="LIVE",
                    scan_all_pairs=False,
                )
        except Exception:
            mkt = None

        mkt = mkt if isinstance(mkt, dict) else {}
        br = mkt.get("best_route") if isinstance(mkt.get("best_route"), dict) else {}
        if low_fee_v3_only and chain_has_v3 and isinstance(mkt.get("opportunities"), list):
            b0 = str(br.get("buy_dex") or mkt.get("buy_dex") or "").strip()
            s0 = str(br.get("sell_dex") or mkt.get("sell_dex") or "").strip()
            if config.is_v2_dex_name(b0, chain_id=target_cid) or config.is_v2_dex_name(s0, chain_id=target_cid):
                v3_best = next(
                    (
                        o for o in mkt["opportunities"]
                        if not config.is_v2_dex_name(o.get("buy_dex"), o, chain_id=target_cid)
                        and not config.is_v2_dex_name(o.get("sell_dex"), o, chain_id=target_cid)
                    ),
                    None,
                )
                if v3_best:
                    br = v3_best
        buy_dex = str(br.get("buy_dex") or mkt.get("buy_dex") or "").strip()
        sell_dex = str(br.get("sell_dex") or mkt.get("sell_dex") or "").strip()
        no_v3_route = bool(
            br.get("no_v3_route", False)
            or (low_fee_v3_only and chain_has_v3 and not (buy_dex and sell_dex))
        )
        route_str = "NO V3 ROUTE" if no_v3_route else (f"{buy_dex} -> {sell_dex}" if (buy_dex and sell_dex) else "N/A")

        spread_raw = br.get("spread_pct") if br.get("spread_pct") is not None else mkt.get("spread_pct", 0.0)
        net_raw = br.get("net_profit_usdt") if br.get("net_profit_usdt") is not None else mkt.get("net_profit", 0.0)
        spread_pct = float(spread_raw or 0.0)
        net_profit_usdt = float(net_raw or 0.0)

        gas_cost_usdt = float(br.get("gas_cost_usdt") if br.get("gas_cost_usdt") is not None else (mkt.get("gas_cost_usdt") or 0.0105))
        if no_v3_route:
            dex_fees_usdt = 0.0
        elif br.get("dex_fees_usdt") is not None:
            dex_fees_usdt = float(br.get("dex_fees_usdt"))
        else:
            b_fee = br.get("buy_fee_pct")
            s_fee = br.get("sell_fee_pct")
            if b_fee is not None or s_fee is not None:
                b_f = float(b_fee if b_fee is not None else default_fee_pct)
                s_f = float(s_fee if s_fee is not None else default_fee_pct)
                dex_fees_usdt = scan_amt * ((b_f + s_f) / 100.0)
            else:
                is_v3_pair = config.is_v3_dex(buy_dex, chain_id=target_cid) and config.is_v3_dex(sell_dex, chain_id=target_cid)
                dex_fees_usdt = scan_amt * (0.0002 if is_v3_pair else 0.006)

        break_even_pct = round(((dex_fees_usdt + gas_cost_usdt + live_min_profit) / max(scan_amt, 1e-6)) * 100.0, 4)
        spread_gap_pct = round(spread_pct - break_even_pct, 4)
        is_guarded = bool(br.get("unrealistic_spread_guard", False))
        exec_status = str(br.get("execution_status") or ("NO_V3_ROUTE" if no_v3_route else "EXECUTABLE"))

        buy_price_raw = br.get("buy_price") if br.get("buy_price") is not None else mkt.get("buy_price")
        sell_price_raw = br.get("sell_price") if br.get("sell_price") is not None else mkt.get("sell_price")
        if (buy_price_raw is None or sell_price_raw is None) and isinstance(mkt.get("prices"), dict):
            px_map = mkt["prices"]
            if buy_price_raw is None and buy_dex in px_map:
                buy_price_raw = px_map.get(buy_dex)
            if sell_price_raw is None and sell_dex in px_map:
                sell_price_raw = px_map.get(sell_dex)
            if no_v3_route and px_map:
                ref_px = next((v for v in px_map.values() if v), None)
                if buy_price_raw is None:
                    buy_price_raw = ref_px
                if sell_price_raw is None:
                    sell_price_raw = ref_px
        buy_price_val = float(buy_price_raw or 0.0)
        sell_price_val = float(sell_price_raw or 0.0)
        price_dec = 4 if ((buy_price_val > 0 and buy_price_val < 10.0) or (sell_price_val > 0 and sell_price_val < 10.0) or pair_str == "USDC/USDT") else 2

        reserves_map = mkt.get("reserves") if isinstance(mkt.get("reserves"), dict) else {}
        dex_px_map = mkt.get("dex_prices") if isinstance(mkt.get("dex_prices"), dict) else {}
        buy_liq_usd = br.get("buy_pool_liquidity_usd")
        if buy_liq_usd is None and buy_dex:
            buy_liq_usd = resolve_quote_pool_liquidity_usd(reserves_map.get(buy_dex) or dex_px_map.get(buy_dex))
        sell_liq_usd = br.get("sell_pool_liquidity_usd")
        if sell_liq_usd is None and sell_dex:
            sell_liq_usd = resolve_quote_pool_liquidity_usd(reserves_map.get(sell_dex) or dex_px_map.get(sell_dex))
        buy_liq_f = round(float(buy_liq_usd), 2) if buy_liq_usd is not None else None
        sell_liq_f = round(float(sell_liq_usd), 2) if sell_liq_usd is not None else None
        below_min_liq = bool(
            min_pool_liq_usd > 0.0
            and (
                (buy_liq_f is not None and buy_liq_f < min_pool_liq_usd)
                or (sell_liq_f is not None and sell_liq_f < min_pool_liq_usd)
            )
        )
        is_illiquid_row = bool(
            no_v3_route
            or br.get("is_illiquid")
            or below_min_liq
            or (spread_pct >= break_even_pct and net_profit_usdt <= 0.0)
        )

        onchain_verified = bool(br.get("onchain_quoter_verified", False))
        if use_prefetched_mc3 and net_profit_usdt > 0.0 and not onchain_verified:
            net_profit_usdt = min(net_profit_usdt, 0.0)

        is_v2_excl = bool(
            low_fee_v3_only
            and chain_has_v3
            and (config.is_v2_dex_name(buy_dex, chain_id=target_cid) or config.is_v2_dex_name(sell_dex, chain_id=target_cid))
        )

        if is_illiquid_row:
            row_status = "ILLIQUID"
        elif is_v2_excl:
            row_status = "WAITING"
        elif not is_guarded and exec_status == "EXECUTABLE" and spread_pct >= break_even_pct and net_profit_usdt >= live_min_profit and (not use_prefetched_mc3 or onchain_verified):
            row_status = "EXECUTE READY"
        elif not is_guarded and net_profit_usdt > -0.05 and (spread_gap_pct >= -0.10 or spread_pct >= 0.20):
            row_status = "NEAR"
        else:
            row_status = "WAITING"

        def _fmt_fee_label(dex_nm: str, fee_bps_val: Any) -> str:
            if "Camelot" in str(dex_nm or ""):
                return "DYNAMIC"
            try:
                bps_i = int(fee_bps_val or 0)
            except (TypeError, ValueError):
                bps_i = 0
            if bps_i <= 0:
                return "--"
            return f"{bps_i / 10000.0 * 100.0:.2f}%"

        buy_fee_bps = int(br.get("buy_fee_tier_bps") or 0)
        sell_fee_bps = int(br.get("sell_fee_tier_bps") or 0)
        fee_tier_label = (
            f"{_fmt_fee_label(buy_dex, buy_fee_bps)} -> {_fmt_fee_label(sell_dex, sell_fee_bps)}"
            if (buy_dex and sell_dex and not no_v3_route)
            else "--"
        )

        return {
            "pair": pair_str,
            "route": route_str,
            "no_v3_route": no_v3_route,
            "buy_dex": buy_dex,
            "sell_dex": sell_dex,
            "buy_fee_bps": buy_fee_bps,
            "sell_fee_bps": sell_fee_bps,
            "fee_tier_label": fee_tier_label,
            "buy_price": round(buy_price_val, price_dec),
            "sell_price": round(sell_price_val, price_dec),
            "price_decimals": price_dec,
            "spread_pct": round(spread_pct, 4),
            "break_even_pct": break_even_pct,
            "spread_gap_pct": spread_gap_pct,
            "net_profit_usdt": round(net_profit_usdt, 4),
            "status": row_status,
            "execution_status": exec_status,
            "unrealistic_spread_guard": is_guarded,
            "gas_cost_usdt": round(gas_cost_usdt, 4),
            "dex_fees_usdt": round(dex_fees_usdt, 4),
            "buy_pool_liquidity_usd": buy_liq_f,
            "sell_pool_liquidity_usd": sell_liq_f,
            "is_illiquid": is_illiquid_row,
            "is_v2_excluded": bool(
                low_fee_v3_only
                and chain_has_v3
                and (config.is_v2_dex_name(buy_dex, chain_id=target_cid) or config.is_v2_dex_name(sell_dex, chain_id=target_cid))
            ),
            "is_best": False,
        }

    with ThreadPoolExecutor(max_workers=len(target_pairs)) as executor:
        rows = list(executor.map(_eval_spread_pair, target_pairs))

    if low_fee_v3_only and chain_has_v3:
        rows = [
            r for r in rows
            if not (r.get("pair") == "GMX/USDC" and (r.get("no_v3_route") or (r.get("is_illiquid") and not r.get("buy_dex"))))
        ]

    best_row = None
    if rows:
        def _best_pair_rank_key(r: Dict[str, Any]) -> Tuple[int, int, float, float]:
            st = str(r.get("status") or "WAITING")
            valid_route = 1 if (not r.get("unrealistic_spread_guard") and not r.get("no_v3_route") and r.get("route") not in ("N/A", "NO V3 ROUTE")) else 0
            spread_val = float(r.get("spread_pct") or 0.0)
            be_val = float(r.get("break_even_pct") or 0.0)
            net_val = float(r.get("net_profit_usdt") or 0.0)
            exec_ok = 1 if (r.get("execution_status") == "EXECUTABLE") else 0
            is_liquid = 1 if (valid_route and not r.get("is_illiquid") and not r.get("is_v2_excluded") and st != "ILLIQUID") else 0
            is_tier1 = 1 if (is_liquid and exec_ok and st == "EXECUTE READY" and spread_val >= be_val and net_val >= live_min_profit) else 0
            if is_tier1:
                return (2, 1, net_val, spread_val)
            if is_liquid:
                return (1, exec_ok, net_val, spread_val)
            return (0, valid_route, net_val, spread_val)

        best_row = max(rows, key=_best_pair_rank_key)
    update_latest_live_quotes(
        rows,
        chain_id=target_cid,
        trade_amount=scan_amt,
        low_fee_v3_only=low_fee_v3_only,
    )
    return rows, best_row, live_min_profit


LATEST_LIVE_QUOTES_LOCK = threading.Lock()
LATEST_LIVE_QUOTES: Dict[str, Any] = {
    "chain_id": 42161,
    "trade_amount": 5.0,
    "low_fee_v3_only": bool(getattr(config, "LOW_FEE_V3_ONLY", True)),
    "rows": [],
    "max_row": None,
    "updated_at_epoch": 0.0,
}


def clear_latest_live_quotes() -> None:
    """Reset in-memory live quote cache used by the 1-second spread logger."""
    with LATEST_LIVE_QUOTES_LOCK:
        LATEST_LIVE_QUOTES.update({
            "chain_id": 42161,
            "trade_amount": 5.0,
            "low_fee_v3_only": config.get_low_fee_v3_only(),
            "rows": [],
            "max_row": None,
            "updated_at_epoch": 0.0,
        })


def _row_uses_v2_dex(r: Dict[str, Any], chain_id: int = 42161) -> bool:
    """Return True if a spread row involves any *_V2 DEX or is marked V2_EXCLUDED."""
    if not isinstance(r, dict):
        return False
    if r.get("is_v2_excluded") or str(r.get("status") or "").upper() == "V2_EXCLUDED":
        return True
    bd = str(r.get("buy_dex") or "").strip()
    sd = str(r.get("sell_dex") or "").strip()
    return bool(
        (bd and config.is_v2_dex_name(bd, chain_id=chain_id))
        or (sd and config.is_v2_dex_name(sd, chain_id=chain_id))
    )


def _pick_best_spread_log_row(rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Select the candidate row with the highest est_net_usdt (matching Dashboard AUTO-BEST)."""
    if not rows:
        return None
    return max(
        rows,
        key=lambda r: (
            float(r.get("net_profit_usdt") if r.get("net_profit_usdt") is not None else -999.0),
            float(r.get("spread_pct") or 0.0),
        ),
    )


def update_latest_live_quotes(
    rows: List[Dict[str, Any]],
    chain_id: int = 42161,
    trade_amount: float = 5.0,
    low_fee_v3_only: Optional[bool] = None,
) -> Optional[Dict[str, Any]]:
    """Update thread-safe LATEST_LIVE_QUOTES snapshot with highest-net-profit eligible pair from latest async scan."""
    cid = int(chain_id)
    v3_only = config.get_low_fee_v3_only() if low_fee_v3_only is None else bool(low_fee_v3_only)
    chain_has_v3 = len(config.CHAIN_REGISTRY.get(cid, {}).get("v3_protocols") or {}) >= 2

    base_rows = [r for r in (rows or []) if isinstance(r, dict) and r.get("route") != "N/A"]
    unguarded_rows = [r for r in base_rows if not r.get("unrealistic_spread_guard")]
    candidate_pool = unguarded_rows if unguarded_rows else base_rows

    if v3_only and chain_has_v3:
        candidate_pool = [r for r in candidate_pool if not _row_uses_v2_dex(r, chain_id=cid)]

    liquid_pool = [
        r for r in candidate_pool
        if not r.get("is_illiquid") and str(r.get("status") or "").upper() != "ILLIQUID"
    ]
    valid_rows = liquid_pool if liquid_pool else candidate_pool

    max_row = _pick_best_spread_log_row(valid_rows)
    with LATEST_LIVE_QUOTES_LOCK:
        LATEST_LIVE_QUOTES["chain_id"] = cid
        LATEST_LIVE_QUOTES["trade_amount"] = float(trade_amount)
        LATEST_LIVE_QUOTES["low_fee_v3_only"] = bool(v3_only)
        if rows:
            LATEST_LIVE_QUOTES["rows"] = [dict(r) for r in rows if isinstance(r, dict)]
        LATEST_LIVE_QUOTES["max_row"] = dict(max_row) if max_row is not None else None
        if max_row is not None:
            LATEST_LIVE_QUOTES["updated_at_epoch"] = time.time()
    return dict(max_row) if max_row else None


_SPREAD_LOGS_CSV_LOCK = threading.Lock()
SPREAD_LOG_CSV_FIELDS = (
    "id",
    "timestamp_ist",
    "epoch_sec",
    "pair",
    "buy_dex",
    "sell_dex",
    "buy_price",
    "sell_price",
    "max_spread_pct",
    "required_spread_pct",
    "est_net_usdt",
)
SPREAD_LOG_EXPORT_CSV_FIELDS = (
    "id",
    "timestamp_ist",
    "epoch_sec",
    "pair",
    "buy_dex",
    "sell_dex",
    "buy_price",
    "sell_price",
    "max_spread_pct",
    "required_spread_pct",
    "peak_status",
    "est_net_usdt",
)


def get_spread_logs_dir() -> str:
    """Return directory path for permanent daily IST CSV spread logs."""
    custom_dir = getattr(config, "SPREAD_LOGS_DIR", "")
    if isinstance(custom_dir, str) and custom_dir.strip():
        return custom_dir.strip()
    base_dir = getattr(config, "BASE_DIR", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_dir, "logs")


def append_spread_log_csv(entry: Dict[str, Any], logs_dir: Optional[str] = None) -> str:
    """Append one 1-second IST spread log row to logs/spread_logs_YYYY-MM-DD.csv and flush."""
    ts_ist = str(entry.get("timestamp_ist") or "")
    if len(ts_ist) >= 10 and ts_ist[4] == "-" and ts_ist[7] == "-":
        ist_date = ts_ist[:10]
    else:
        ist_date = database.format_ist_date(entry.get("epoch_sec"))

    target_dir = logs_dir or get_spread_logs_dir()
    os.makedirs(target_dir, exist_ok=True)
    csv_path = os.path.join(target_dir, f"spread_logs_{ist_date}.csv")

    row_vals = [
        int(entry.get("id") or 0),
        ts_ist,
        int(entry.get("epoch_sec") or 0),
        str(entry.get("pair") or ""),
        str(entry.get("buy_dex") or ""),
        str(entry.get("sell_dex") or ""),
        float(entry.get("buy_price") or 0.0),
        float(entry.get("sell_price") or 0.0),
        float(entry.get("max_spread_pct") or 0.0),
        float(entry.get("required_spread_pct") or 0.0),
        float(entry.get("est_net_usdt") or 0.0),
    ]
    with _SPREAD_LOGS_CSV_LOCK:
        need_header = (not os.path.exists(csv_path)) or (os.path.getsize(csv_path) == 0)
        with open(csv_path, "a", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            if need_header:
                writer.writerow(list(SPREAD_LOG_CSV_FIELDS))
            writer.writerow(row_vals)
            fh.flush()
    return csv_path


def write_spread_log_tick_from_memory(tick_epoch: Optional[int] = None) -> Dict[str, Any]:
    """Perform an instant (<2ms) in-memory read of LATEST_LIVE_QUOTES and save permanently to SQLite + CSV."""
    epoch_sec = int(tick_epoch if tick_epoch is not None else time.time())
    ts_ist = database.format_ist_timestamp(epoch_sec)

    with LATEST_LIVE_QUOTES_LOCK:
        cid_snap = int(LATEST_LIVE_QUOTES.get("chain_id") or 42161)
        v3_only_snap = bool(config.get_low_fee_v3_only())
        updated_epoch = float(LATEST_LIVE_QUOTES.get("updated_at_epoch") or 0.0)
        max_row = dict(LATEST_LIVE_QUOTES["max_row"]) if isinstance(LATEST_LIVE_QUOTES.get("max_row"), dict) else None
        rows_snap = [dict(r) for r in (LATEST_LIVE_QUOTES.get("rows") or []) if isinstance(r, dict)]

    if updated_epoch > 0.0 and (time.time() - updated_epoch) > 15.0:
        return {"skipped": True, "reason": "STALE_QUOTES"}

    chain_has_v3 = len(config.CHAIN_REGISTRY.get(cid_snap, {}).get("v3_protocols") or {}) >= 2
    if v3_only_snap and chain_has_v3 and max_row and _row_uses_v2_dex(max_row, chain_id=cid_snap):
        v3_cands = [
            r for r in rows_snap
            if r.get("route") != "N/A"
            and not r.get("unrealistic_spread_guard")
            and not _row_uses_v2_dex(r, chain_id=cid_snap)
            and not r.get("is_illiquid")
            and str(r.get("status") or "").upper() != "ILLIQUID"
        ]
        max_row = _pick_best_spread_log_row(v3_cands)

    if max_row:
        entry = {
            "timestamp_ist": ts_ist,
            "epoch_sec": epoch_sec,
            "pair": str(max_row.get("pair") or "WARMING_UP"),
            "buy_dex": str(max_row.get("buy_dex") or ""),
            "sell_dex": str(max_row.get("sell_dex") or ""),
            "buy_price": float(max_row.get("buy_price") or 0.0),
            "sell_price": float(max_row.get("sell_price") or 0.0),
            "max_spread_pct": float(max_row.get("spread_pct") or 0.0),
            "required_spread_pct": float(max_row.get("break_even_pct") or 0.0),
            "est_net_usdt": float(max_row.get("net_profit_usdt") or 0.0),
        }
    else:
        entry = {
            "timestamp_ist": ts_ist,
            "epoch_sec": epoch_sec,
            "pair": "WARMING_UP",
            "buy_dex": "WARMING_UP",
            "sell_dex": "WARMING_UP",
            "buy_price": 0.0,
            "sell_price": 0.0,
            "max_spread_pct": 0.0,
            "required_spread_pct": 0.0,
            "est_net_usdt": 0.0,
        }

    row_id = database.record_spread_log_24h(entry)
    saved = {"id": row_id, **entry}
    try:
        saved["csv_path"] = append_spread_log_csv(saved)
    except Exception:
        pass
    return saved


def collect_max_spread_log_tick(
    chain_id: int = 42161,
    trade_amount: float = 5.0,
    tick_epoch: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Refresh LATEST_LIVE_QUOTES across all 6 core Arbitrum pairs and record max-spread tick in IST."""
    rows, _, _ = _compute_live_spread_rows(target_cid=chain_id, scan_amt=trade_amount, uid=None)
    if not any(isinstance(r, dict) and r.get("route") != "N/A" for r in (rows or [])):
        return None
    return write_spread_log_tick_from_memory(tick_epoch=tick_epoch)


_spread_collector_thread: Optional[threading.Thread] = None
_quote_refresh_thread: Optional[threading.Thread] = None
_spread_collector_lock = threading.Lock()
_stop_spread_collector_event = threading.Event()


def start_background_quote_refresher(
    chain_id: int = 42161,
    trade_amount: float = 5.0,
    interval_sec: float = 1.5,
) -> bool:
    """Run RPC/Multicall3 quote fetching asynchronously so it never blocks the 1-second SQLite logger."""
    global _quote_refresh_thread
    with _spread_collector_lock:
        if _quote_refresh_thread is not None and _quote_refresh_thread.is_alive():
            return False

        def _refresh_loop() -> None:
            while not _stop_spread_collector_event.is_set():
                try:
                    _compute_live_spread_rows(target_cid=chain_id, scan_amt=trade_amount, uid=None)
                except Exception:
                    pass
                if _stop_spread_collector_event.wait(max(0.5, float(interval_sec))):
                    break

        qt = threading.Thread(target=_refresh_loop, daemon=True, name="AsyncQuoteRefreshWorker")
        _quote_refresh_thread = qt
        qt.start()
        return True


def stop_background_quote_refresher(timeout: float = 2.0) -> bool:
    """Stop the async quote refresh worker cleanly."""
    global _quote_refresh_thread
    _stop_spread_collector_event.set()
    with _spread_collector_lock:
        qt = _quote_refresh_thread
    if qt is not None and qt.is_alive():
        qt.join(timeout=timeout)
    with _spread_collector_lock:
        _quote_refresh_thread = None
    return True


_ws_listener_lock = threading.Lock()


def start_background_ws_listener() -> bool:
    """Start the singleton Arbitrum V3 WebSocket Swap event listener safely (1-worker Gunicorn)."""
    ws_url = config.resolve_arbitrum_ws_rpc_url() if hasattr(config, "resolve_arbitrum_ws_rpc_url") else ""
    if not ws_url:
        return False
    with _ws_listener_lock:
        try:
            import dex_engine as _dex_engine_mod
            existing = _dex_engine_mod.get_arbitrum_swap_listener()
            if existing is not None and existing._thread is not None and existing._thread.is_alive():
                return True

            def _on_ws_swap(ev: Dict[str, Any]) -> None:
                _wake_auto_trader_event.set()
                try:
                    arbitrage.trigger_event_driven_arbitrage_check(ev, auto_execute=False)
                except Exception:
                    pass

            _dex_engine_mod.start_arbitrum_swap_listener(chain_id=42161, on_swap=_on_ws_swap)
            return True
        except Exception as exc:
            print(f"[WS Listener] Failed to start Arbitrum Swap stream: {exc}", flush=True)
            return False


def stop_background_ws_listener(timeout: float = 2.0) -> None:
    """Stop the singleton Arbitrum V3 WebSocket Swap event listener."""
    with _ws_listener_lock:
        try:
            import dex_engine as _dex_engine_mod
            _dex_engine_mod.stop_arbitrum_swap_listener(timeout=timeout)
        except Exception:
            pass


def start_background_spread_collector(with_quote_refresh: bool = True) -> bool:
    """Start wall-clock aligned 1.0s SQLite spread logger (reads LATEST_LIVE_QUOTES with zero RPC blocking)."""
    global _spread_collector_thread
    try:
        database.cleanup_expired_spread_logs(retention_days=database.SPREAD_LOG_RETENTION_DAYS)
    except Exception:
        pass
    with _spread_collector_lock:
        if _spread_collector_thread is not None and _spread_collector_thread.is_alive():
            return False
        _stop_spread_collector_event.clear()

        def _collector_loop() -> None:
            next_sec = float(math.floor(time.time()) + 1)
            while not _stop_spread_collector_event.is_set():
                delay = max(0.0, next_sec - time.time())
                if delay > 0 and _stop_spread_collector_event.wait(delay):
                    break
                if _stop_spread_collector_event.is_set():
                    break
                tick_ep = int(round(next_sec))
                try:
                    write_spread_log_tick_from_memory(tick_epoch=tick_ep)
                except Exception:
                    pass
                next_sec += 1.0
                if (time.time() - next_sec) > 5.0:
                    next_sec = float(math.floor(time.time()) + 1)

        t = threading.Thread(target=_collector_loop, daemon=True, name="SpreadLogs24hCollector")
        _spread_collector_thread = t
        t.start()

    if with_quote_refresh:
        start_background_quote_refresher()
        start_background_ws_listener()
    return True


def stop_background_spread_collector(timeout: float = 2.0) -> bool:
    """Stop both the 1-second SQLite spread logger and async quote refresh thread cleanly."""
    global _spread_collector_thread
    _stop_spread_collector_event.set()
    with _spread_collector_lock:
        t = _spread_collector_thread
    if t is not None and t.is_alive():
        t.join(timeout=timeout)
    stop_background_quote_refresher(timeout=timeout)
    stop_background_ws_listener(timeout=timeout)
    with _spread_collector_lock:
        _spread_collector_thread = None
    return True


if "pytest" not in sys.modules:
    start_background_spread_collector()


@app.route("/api/live-spreads", methods=["GET"])
def live_spreads_api():
    """Lightweight cached multi-pair spread comparison for Arbitrum One (chain_id=42161)."""
    try:
        uid = _resolve_optional_user_id()
        req_chain = request.args.get("chain_id")
        try:
            target_cid = int(req_chain) if req_chain is not None and str(req_chain).strip() != "" else 42161
        except (TypeError, ValueError):
            target_cid = 42161
        if target_cid not in config.CHAIN_REGISTRY:
            target_cid = 42161

        req_amt_raw = request.args.get("amount") or request.args.get("trade_amount")
        try:
            scan_amt = float(req_amt_raw) if req_amt_raw is not None and str(req_amt_raw).strip() != "" else 5.0
        except (TypeError, ValueError):
            scan_amt = 5.0
        scan_amt = max(float(getattr(config, "MIN_TRADE_AMOUNT", 0.0001)), scan_amt)

        all_pairs_raw = str(request.args.get("all_pairs") or "").strip().lower()
        all_pairs_flag = all_pairs_raw in ("1", "true", "yes", "on")
        eval_pairs = _get_all_chain_pairs(target_cid) if all_pairs_flag else _LIVE_SPREADS_PAIRS

        cache_key = (target_cid, round(scan_amt, 4), int(uid or 0) + (1000000 if all_pairs_flag else 0))
        now_mono = time.monotonic()
        with _LIVE_SPREADS_CACHE_LOCK:
            cached_entry = _LIVE_SPREADS_CACHE.get(cache_key)
            if cached_entry and (now_mono - float(cached_entry.get("stored_at", 0.0))) < _LIVE_SPREADS_CACHE_TTL_SEC:
                payload = dict(cached_entry["payload"])
                payload["cached"] = True
                return jsonify(payload)

        # Singleflight lock ensures concurrent browser polls share one Multicall3 refresh
        inflight_lk = _get_live_spreads_inflight_lock(cache_key)
        with inflight_lk:
            now_mono = time.monotonic()
            with _LIVE_SPREADS_CACHE_LOCK:
                cached_entry = _LIVE_SPREADS_CACHE.get(cache_key)
                if cached_entry and (now_mono - float(cached_entry.get("stored_at", 0.0))) < _LIVE_SPREADS_CACHE_TTL_SEC:
                    payload = dict(cached_entry["payload"])
                    payload["cached"] = True
                    return jsonify(payload)

            rows, best_row, live_min_profit = _compute_live_spread_rows(
                target_cid=target_cid,
                scan_amt=scan_amt,
                uid=uid,
                pairs=eval_pairs,
            )
            best_pair_name = best_row["pair"] if best_row else eval_pairs[0]
            for r in rows:
                r["is_best"] = (r["pair"] == best_pair_name)

            now_ts_ms = time.time() * 1000.0
            spread_u_cfg = load_all_bot_settings(user_id=uid) if uid else None
            payload = {
                "success": True,
                "chain_id": target_cid,
                "trade_amount": scan_amt,
                "live_min_net_profit_usdt": live_min_profit,
                "required_net_profit_usdt": round(live_min_profit, 6),
                "min_pool_liquidity_usd": config.get_min_pool_liquidity_usd(spread_u_cfg),
                "low_fee_v3_only": config.get_low_fee_v3_only(spread_u_cfg),
                "best_pair": best_pair_name,
                "best_route": best_row,
                "cached": False,
                "ttl_seconds": _LIVE_SPREADS_CACHE_TTL_SEC,
                "updated_at": utc_now_iso(),
                "updated_at_ist": database._format_ist_timestamp() if hasattr(database, "_format_ist_timestamp") else utc_now_iso(),
                "timestamp": now_ts_ms,
                "rows": rows,
            }
            with _LIVE_SPREADS_CACHE_LOCK:
                _LIVE_SPREADS_CACHE[cache_key] = {
                    "stored_at": time.monotonic(),
                    "payload": payload,
                }
            return jsonify(payload)
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


@app.route("/api/spread-logs", methods=["GET"])
def spread_logs_api():
    """Return paginated 5-day IST max-spread logs, today's IST count, 5-day buckets, and peak summary."""
    try:
        raw_limit = request.args.get("limit", "200")
        raw_offset = request.args.get("offset", "0")
        pair_filter = str(request.args.get("pair", "ALL") or "ALL").strip()
        date_filter = str(request.args.get("date") or request.args.get("ist_date") or "ALL").strip()
        peaks_only = str(request.args.get("peaks_only", "false") or "false").strip().lower() in ("1", "true", "yes", "on")
        positive_only = str(request.args.get("positive_only", "false") or "false").strip().lower() in ("1", "true", "yes", "on")
        raw_min_net = request.args.get("min_net")
        min_net_val: Optional[float] = None
        if raw_min_net is not None and str(raw_min_net).strip() != "":
            try:
                parsed_min_net = float(raw_min_net)
                if math.isfinite(parsed_min_net):
                    min_net_val = parsed_min_net
                    if parsed_min_net >= 0.0:
                        positive_only = True
            except (TypeError, ValueError):
                return jsonify({"success": False, "message": "Invalid min_net parameter; expected numeric value."}), 400
        if date_filter.lower() != "all" and not re.match(r"^\d{4}-\d{2}-\d{2}$", date_filter):
            return jsonify({"success": False, "message": "Invalid date format; expected YYYY-MM-DD or all."}), 400
        try:
            limit_val = max(1, min(500, int(raw_limit)))
        except (TypeError, ValueError):
            limit_val = 200
        try:
            offset_val = max(0, int(raw_offset))
        except (TypeError, ValueError):
            offset_val = 0

        res = database.get_spread_logs_24h(
            limit=limit_val,
            offset=offset_val,
            pair=pair_filter,
            peaks_only=peaks_only,
            ist_date=date_filter,
            positive_only=positive_only,
            min_net=min_net_val,
        )
        today_cnt = int(res.get("today_count", 0))
        sl_uid = _resolve_optional_user_id()
        sl_cfg = load_all_bot_settings(user_id=sl_uid) if sl_uid else {}
        return jsonify({
            "success": True,
            **res,
            "trade_amount": float((sl_cfg or {}).get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0))),
            "today_label": f"{today_cnt:,} / {res['max_rows']:,} (1 log/sec)",
            "capacity_label": f"{today_cnt:,} / {res['max_rows']:,} (1 log/sec)",
            "total_permanent_records": res["total_count"],
        })
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


@app.route("/api/spread-logs/export.csv", methods=["GET"])
@app.route("/api/spread-logs/download", methods=["GET"])
def spread_logs_export_csv_api():
    """Stream retained IST max-spread logs as a downloadable CSV file (per-day or 5-day all)."""
    try:
        date_param = str(request.args.get("date") or request.args.get("ist_date") or "all").strip()
        pair_param = str(request.args.get("pair", "ALL") or "ALL").strip()
        peaks_only = str(request.args.get("peaks_only", "false") or "false").strip().lower() in ("1", "true", "yes", "on")
        positive_only = str(request.args.get("positive_only", "false") or "false").strip().lower() in ("1", "true", "yes", "on")
        raw_min_net = request.args.get("min_net")
        min_net_val: Optional[float] = None
        if raw_min_net is not None and str(raw_min_net).strip() != "":
            try:
                parsed_min_net = float(raw_min_net)
                if math.isfinite(parsed_min_net):
                    min_net_val = parsed_min_net
                    if parsed_min_net >= 0.0:
                        positive_only = True
            except (TypeError, ValueError):
                return jsonify({"success": False, "message": "Invalid min_net parameter; expected numeric value."}), 400
        if not date_param:
            date_param = "all"
        if date_param.lower() != "all" and not re.match(r"^\d{4}-\d{2}-\d{2}$", date_param):
            return jsonify({"success": False, "message": "Invalid date format; expected YYYY-MM-DD or all."}), 400

        rows = database.query_spread_logs_for_export(
            date_ist=date_param,
            pair=pair_param,
            positive_only=positive_only,
            peaks_only=peaks_only,
            min_net=min_net_val,
        )
        peak_row = None
        peak_key = None
        for r in rows:
            net_val = float(r.get("est_net_usdt") if r.get("est_net_usdt") is not None else -999.0)
            sp_val = float(r.get("max_spread_pct") or 0.0)
            row_id = int(r.get("id") or 0)
            cand_key = (net_val, sp_val, row_id)
            if peak_key is None or cand_key > peak_key:
                peak_key = cand_key
                peak_row = r

        peak_spread_str = f"{float(peak_row['max_spread_pct']):+.4f}%" if peak_row else "0.0000%"
        peak_pair_str = str(peak_row.get("pair") or "--") if peak_row else "--"
        peak_route_str = (
            f"{peak_row['buy_dex']} -> {peak_row['sell_dex']}"
            if peak_row and peak_row.get("buy_dex") and peak_row.get("sell_dex")
            else "N/A"
        )
        peak_ts_str = str(peak_row.get("timestamp_ist") or "--") if peak_row else "--"

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "# Summary",
            f"Peak Spread %: {peak_spread_str}",
            f"Peak Pair: {peak_pair_str}",
            f"Route: {peak_route_str}",
            f"Peak IST Timestamp: {peak_ts_str}",
            f"Scope: {date_param}",
            f"Total Rows: {len(rows)}",
        ])
        writer.writerow(list(SPREAD_LOG_EXPORT_CSV_FIELDS))
        for r in rows:
            writer.writerow([
                r["id"],
                r["timestamp_ist"],
                r["epoch_sec"],
                r["pair"],
                r["buy_dex"],
                r["sell_dex"],
                r["buy_price"],
                r["sell_price"],
                r["max_spread_pct"],
                r["required_spread_pct"],
                r.get("peak_status", "NORMAL"),
                r["est_net_usdt"],
            ])

        dl_filename = (
            f"arbipulse_spread_logs_{date_param}.csv"
            if date_param.lower() != "all"
            else "arbipulse_spread_logs_all_5d.csv"
        )
        return Response(
            buf.getvalue(),
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename={dl_filename}"},
        )
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


@app.route("/api/pair/switch", methods=["POST"])
@require_user_auth
def switch_pair_api():
    """Quick-switch active trading pair (or AUTO best-spread mode) for authenticated user."""
    try:
        uid = g.user_id
        data = request.get_json(silent=True) or {}
        user_settings = load_all_bot_settings(user_id=uid)
        req_cid = data.get("chain_id")
        try:
            active_cid = int(req_cid) if req_cid is not None else int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
        except (TypeError, ValueError):
            active_cid = int(user_settings.get("chain_id", getattr(config, "CHAIN_ID", 42161)))

        if active_cid not in config.CHAIN_REGISTRY:
            return jsonify({"success": False, "message": f"Unsupported chain ID: {active_cid}"}), 400

        supported_pairs = _get_chain_supported_pairs(active_cid)
        all_chain_pairs = [str(p) for p in config.CHAIN_REGISTRY[active_cid].get("pairs", [])]
        valid_pairs = list(dict.fromkeys(supported_pairs + all_chain_pairs))

        raw_symbol = str(data.get("symbol") or "").strip()
        raw_mode = str(data.get("pair_mode") or "").strip().lower()
        buy_dex = str(data.get("buy_dex") or "").strip()
        sell_dex = str(data.get("sell_dex") or "").strip()

        if raw_symbol.upper() == "AUTO" or raw_mode == "auto":
            save_bot_setting("pair_mode", "auto", user_id=uid)
            save_bot_setting("preferred_buy_dex", "", user_id=uid)
            save_bot_setting("preferred_sell_dex", "", user_id=uid)
            default_sym = str(config.CHAIN_REGISTRY[active_cid].get("default_symbol") or (supported_pairs[0] if supported_pairs else "WETH/USDT"))
            if not user_settings.get("symbol"):
                save_bot_setting("symbol", default_sym, user_id=uid)
            updated = load_all_bot_settings(user_id=uid)
            _invalidate_market_and_spread_caches(user_id=uid)
            pair_sel = _resolve_pair_selection(active_cid, updated)
            return jsonify({
                "success": True,
                "symbol": "AUTO",
                "active_symbol": pair_sel["active_symbol"],
                "pair_mode": "auto",
                "preferred_buy_dex": "",
                "preferred_sell_dex": "",
                "supported_pairs": supported_pairs,
                "settings": current_settings(user_id=uid),
                "message": "Auto-Pair best-spread scanner enabled.",
            })

        if not raw_symbol or "/" not in raw_symbol:
            return jsonify({"success": False, "message": "Invalid pair format. Expected BASE/QUOTE or AUTO."}), 400
        if valid_pairs and raw_symbol not in valid_pairs:
            return jsonify({
                "success": False,
                "message": f"Pair {raw_symbol} is not supported on {config.CHAIN_REGISTRY[active_cid].get('label', active_cid)}. Supported: {valid_pairs}",
            }), 400

        save_bot_setting("symbol", raw_symbol, user_id=uid)
        save_bot_setting("pair_mode", "manual", user_id=uid)
        save_bot_setting("preferred_buy_dex", buy_dex if (buy_dex and sell_dex) else "", user_id=uid)
        save_bot_setting("preferred_sell_dex", sell_dex if (buy_dex and sell_dex) else "", user_id=uid)
        _invalidate_market_and_spread_caches(user_id=uid)
        route_note = f" ({buy_dex} -> {sell_dex})" if (buy_dex and sell_dex) else ""
        return jsonify({
            "success": True,
            "symbol": raw_symbol,
            "active_symbol": raw_symbol,
            "pair_mode": "manual",
            "preferred_buy_dex": buy_dex if (buy_dex and sell_dex) else "",
            "preferred_sell_dex": sell_dex if (buy_dex and sell_dex) else "",
            "supported_pairs": supported_pairs,
            "settings": current_settings(user_id=uid),
            "message": f"Trading pair switched to {raw_symbol}{route_note}",
        })
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


@app.route("/api/flashloan/calculate", methods=["POST"])
def flashloan_calculate_api():
    """Calculate potential profits, protocol fee, gas, and price impact for Aave V3 flashloan on Base L2."""
    try:
        data = request.get_json(silent=True) or {}
        try:
            amount = float(data.get("amount", 10000.0))
            if amount <= 0:
                raise ValueError
        except (ValueError, TypeError):
            return jsonify({"success": False, "message": "Invalid loan amount. Must be a positive number."}), 400

        pair = data.get("pair", getattr(config, "SYMBOL", "WETH/USDC"))
        provider = data.get("provider", "Aave V3 (Base L2)")

        parts = pair.split("/")
        base_sym = parts[0] if len(parts) > 0 else "WETH"
        quote_sym = parts[1] if len(parts) > 1 else "USDC"

        # Aave V3 flashloan fee is 0.05% (5 bps)
        fee_pct = 0.05
        loan_fee_usd = amount * (fee_pct / 100.0)

        active_chain_id = int(data.get("chain_id")) if data.get("chain_id") and int(data.get("chain_id")) in config.CHAIN_REGISTRY else int(getattr(config, "CHAIN_ID", 42161))
        from dex_engine import get_all_dex_quotes, estimate_arbitrage_gas_cost_usd, is_v3_execution_ready
        quotes = get_all_dex_quotes(amount, base_sym, quote_sym, chain_id=active_chain_id)
        if not quotes or len(quotes) < 2:
            return jsonify({"success": False, "message": "Insufficient DEX liquidity quotes for calculation."}), 400

        prices = {k: v["spot_price"] for k, v in quotes.items() if v.get("spot_price", 0) > 0}
        if len(prices) < 2:
            return jsonify({"success": False, "message": "Insufficient DEX liquidity quotes for calculation."}), 400

        min_dex = min(prices, key=prices.get)
        max_dex = max(prices, key=prices.get)
        buy_p = prices[min_dex]
        sell_p = prices[max_dex]

        spread_pct = ((sell_p - buy_p) / buy_p) * 100.0 if buy_p > 0 else 0.0

        gas_info = estimate_arbitrage_gas_cost_usd(sell_p, gas_units=300000, chain_id=active_chain_id)
        gas_cost_usd = gas_info.get("gas_cost_usd", 0.0045)

        buy_q = quotes[min_dex]
        sell_q = quotes[max_dex]
        buy_impact = buy_q.get("price_impact_pct", 0.05)
        sell_impact = sell_q.get("price_impact_pct", 0.05)
        total_impact_pct = buy_impact + sell_impact

        gross_profit_usd = amount * (spread_pct / 100.0)
        impact_loss_usd = amount * (total_impact_pct / 100.0)
        net_profit_usd = gross_profit_usd - loan_fee_usd - gas_cost_usd - impact_loss_usd
        net_margin_pct = (net_profit_usd / amount) * 100.0 if amount > 0 else 0.0

        return jsonify({
            "success": True,
            "borrow_amount_usd": round(amount, 2),
            "pair": pair,
            "provider": provider,
            "fee_pct": fee_pct,
            "flashloan_fee_usd": round(loan_fee_usd, 4),
            "gas_cost_usd": round(gas_cost_usd, 4),
            "buy_dex": min_dex,
            "sell_dex": max_dex,
            "spread_pct": round(spread_pct, 2),
            "price_impact_pct": round(total_impact_pct, 3),
            "gross_profit_usd": round(gross_profit_usd, 4),
            "net_profit_usd": round(net_profit_usd, 4),
            "net_margin_pct": round(net_margin_pct, 2),
            "is_profitable": net_profit_usd > 0,
            "recommended_max_loan": round(min(amount * 2, 50000.0), 0) if total_impact_pct < 0.5 else round(amount * 0.5, 0)
        })
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


@app.route("/api/trades/export", methods=["GET"])
@require_user_auth
def export_trades_api():
    """Export verified trade audit log in CSV or JSON format strictly for authenticated user."""
    try:
        uid = g.user_id
        export_format = request.args.get("format", "csv").lower()
        filter_mode = request.args.get("mode", "ALL")

        from database import get_all_trades
        trades = get_all_trades(limit=1000, mode=filter_mode, user_id=uid)

        if export_format == "json":
            return jsonify({
                "success": True,
                "exported_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
                "total_trades": len(trades),
                "trades": trades
            })

        import csv
        import io
        from flask import Response

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "ID", "Tx Hash", "Chain ID", "Buy DEX", "Sell DEX", "Token Pair",
            "Amount In (USDT)", "Amount Out", "Gross Profit ($)", "Net Profit ($)",
            "Gas Used", "Gas Price (Gwei)", "Gas Cost ($)", "Price Impact (%)",
            "Slippage (%)", "Status", "Mode", "Timestamp"
        ])

        for t in trades:
            writer.writerow([
                t.get("id", ""),
                t.get("tx_hash", ""),
                t.get("chain_id", ""),
                t.get("buy_dex", ""),
                t.get("sell_dex", ""),
                t.get("token_pair", ""),
                t.get("amount_in", 0),
                t.get("amount_out", 0),
                t.get("gross_profit", 0),
                t.get("net_profit", 0),
                t.get("gas_used", 0),
                t.get("gas_price_gwei", 0),
                t.get("gas_cost_usdt", 0),
                t.get("price_impact", 0),
                t.get("slippage", 0),
                t.get("status", ""),
                t.get("mode", ""),
                t.get("created_at", "")
            ])

        csv_content = output.getvalue()
        output.close()

        filename = f"dex_arbitrage_trades_{int(time.time())}.csv"
        return Response(
            csv_content,
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)}), 500


@app.route("/api/health", methods=["GET"])
def health_check():
    return jsonify({
        "success": True,
        "status": "running",
        "mode": config.TRADING_MODE,
        "live_trading_armed": bool(getattr(config, "LIVE_TRADING_ARMED", False) or _has_persisted_armed_live_user()),
        "auto_trade_enabled": config.AUTO_TRADE_ENABLED,
        "emergency_stop": emergency_stop_active(),
        "chain": config.DEFAULT_CHAIN,
        "chain_id": config.CHAIN_ID,
        "dexes": config.SUPPORTED_DEXES,
        "server_time_utc": utc_now_iso(),
        "server_timestamp_ms": utc_now_ms(),
    })


@app.route("/api/auth/verify", methods=["GET", "POST"])
@require_user_auth
def verify_auth_api():
    """Verify that current session is authenticated."""
    return jsonify({
        "success": True,
        "user_id": g.user_id,
        "message": "User session is valid and authenticated."
    })


# =====================================================
# ERROR HANDLERS
# =====================================================

@app.errorhandler(404)
def handle_404(e):
    if request.path.startswith("/api/"):
        return jsonify({"success": False, "message": f"API endpoint not found: {request.path}"}), 404
    return render_template("index.html")


@app.errorhandler(500)
def handle_500(e):
    if request.path.startswith("/api/"):
        return jsonify({"success": False, "message": f"Internal server error: {str(e)}"}), 500
    return render_template("index.html")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", getattr(config, "PORT", 5000)))
    host = os.environ.get("HOST", getattr(config, "HOST", "127.0.0.1"))
    app.run(host=host, port=port, debug=False)

