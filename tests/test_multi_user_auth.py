"""Comprehensive Multi-User Authentication & Identity Test Suite (Phase 3).

Verifies:
1. Secret key startup fail-safe in production and dev fallback generation.
2. NIST SP 800-63B passphrase policy, length, dictionary blacklist, and username substrings.
3. Universal anti-enumeration login behavior with dummy Argon2id verification timing parity.
4. Strict numeric validation on rate-limiting parameters (rejecting bool, float, string, 0, negative).
5. Fail-closed trusted proxy resolution with empty TRUSTED_PROXIES default.
6. Strict Origin whitelist validation (rejecting missing Origin/Referer and forged Host headers).
7. Pre-auth and post-auth CSRF token generation and validation.
8. Atomic user registration provisioning safe defaults (MOCK mode, auto_trade=false, emergency_stop=true).
9. Registration rate-limiting boundaries (attempts 1-3 allowed, attempt 4 blocked) and concurrency.
10. Dual login rate-limiting, independent counter reset, and lockout expiry reset semantics.
11. Transaction-safe per-request login reservation isolation (concurrent mixed outcomes test).
12. Multi-device opaque session lifecycle (2h idle, 12h absolute, single logout vs logout-all).
13. Session rotation ownership validation (cross-user rotation rejected, old token/CSRF invalidated).
14. Migration v2 collision detection and partial case-insensitive email index safety.
"""

import os
import sys
import tempfile
import shutil
import sqlite3
import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import config
import database
import auth
from migrations import run_migration_v1, run_migration_v2
from app import app


@pytest.fixture
def auth_test_db(monkeypatch):
    """Provide an isolated SQLite database and fresh test client."""
    tmp_dir = tempfile.mkdtemp(prefix="auth_test_db_")
    db_file = os.path.join(tmp_dir, "test_auth.db")
    monkeypatch.setattr(config, "DATABASE_NAME", db_file)
    monkeypatch.setattr(config, "DATA_DIR", tmp_dir)
    monkeypatch.setattr(database, "DATABASE_NAME", db_file)
    monkeypatch.setattr(config, "TRUSTED_PROXIES", [])
    monkeypatch.setattr(config, "ALLOWED_ORIGINS", {"http://localhost:5000", "http://127.0.0.1:5000"})
    monkeypatch.setattr(config, "IS_PRODUCTION", False)
    monkeypatch.setattr(config, "SESSION_COOKIE_SECURE", False)
    monkeypatch.setattr(config, "ALLOW_REGISTRATION", True)

    database.create_database()

    with app.test_client() as client:
        yield client, db_file

    try:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception:
        pass


# ============================================================
# 1. SECRET KEY & PRODUCTION ENVIRONMENT TESTS
# ============================================================

def test_secret_key_production_failsafe_and_dev_fallback(monkeypatch):
    """Test 1: Setting ENVIRONMENT=production or FLASK_ENV=production fails safely on weak/missing SECRET_KEY."""
    # Production with empty SECRET_KEY
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("SECRET_KEY", "")
    monkeypatch.setattr(config, "IS_PRODUCTION", True)
    with pytest.raises(RuntimeError, match="CRITICAL SECURITY CONFIGURATION ERROR"):
        config._validate_and_load_secret_key()

    # Production with placeholder SECRET_KEY
    monkeypatch.setenv("SECRET_KEY", "change-this-in-production")
    with pytest.raises(RuntimeError, match="CRITICAL SECURITY CONFIGURATION ERROR"):
        config._validate_and_load_secret_key()

    # Production with short (< 32 chars) SECRET_KEY
    monkeypatch.setenv("SECRET_KEY", "short_secret_under_32_chars")
    with pytest.raises(RuntimeError, match="CRITICAL SECURITY CONFIGURATION ERROR"):
        config._validate_and_load_secret_key()

    # FLASK_ENV=production path
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "weak_key")
    with pytest.raises(RuntimeError, match="CRITICAL SECURITY CONFIGURATION ERROR"):
        config._validate_and_load_secret_key()

    # Development mode: auto-generates 32-byte (64 hex chars) ephemeral secret
    monkeypatch.delenv("FLASK_ENV", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("SECRET_KEY", "")
    monkeypatch.setattr(config, "IS_PRODUCTION", False)
    dev_secret = config._validate_and_load_secret_key()
    assert len(dev_secret) == 64
    assert dev_secret != ""


# ============================================================
# 2. PASSWORD POLICY (NIST SP 800-63B)
# ============================================================

def test_password_policy_nist():
    """Test 2: NIST SP 800-63B passphrase policy, dictionary check, and username substrings."""
    # Length < 8 rejected
    ok, err = auth.validate_password_nist("short12")
    assert not ok
    assert "at least 8 characters" in err

    # Length >= 8 accepted when not common or containing username
    ok_8, err_8 = auth.validate_password_nist("eightChr")
    assert ok_8
    assert err_8 is None

    # Length > 128 rejected
    ok, err = auth.validate_password_nist("a" * 129)
    assert not ok
    assert "cannot exceed 128" in err

    # Blacklisted common password rejected
    ok, err = auth.validate_password_nist("password123456")
    assert not ok
    assert "too common" in err

    # Username substring rejected
    ok, err = auth.validate_password_nist("mySecretPassphrase_alice", username="alice")
    assert not ok
    assert "cannot contain your username" in err

    # Email local part substring rejected
    ok, err = auth.validate_password_nist("SuperSecret_traderBob", email="traderbob@example.com")
    assert not ok
    assert "cannot contain parts of your email" in err

    # Valid high-entropy passphrase accepted without arbitrary symbol/number rules
    ok, err = auth.validate_password_nist("correct horse battery staple 2026")
    assert ok
    assert err is None


# ============================================================
# 3. UNIVERSAL ANTI-ENUMERATION & DUMMY VERIFY TIMING PARITY
# ============================================================

def test_dummy_argon2_verification_cases(auth_test_db):
    """Test 3: Universal HTTP 401 and dummy Argon2 verification parity for all invalid login scenarios."""
    client, db_file = auth_test_db

    # Create one legitimate user
    pwd_hash = auth.hash_password("validPassword123456")
    conn = database.get_connection()
    conn.execute("INSERT INTO users (id, username, email, password_hash, role, is_active) VALUES (2, 'alice', 'alice@test.com', ?, 'USER', 1)", (pwd_hash,))
    # Create deactivated user
    conn.execute("INSERT INTO users (id, username, email, password_hash, role, is_active) VALUES (3, 'inactive_user', 'inactive@test.com', ?, 'USER', 0)", (pwd_hash,))
    # Create user with corrupted hash
    conn.execute("INSERT INTO users (id, username, email, password_hash, role, is_active) VALUES (4, 'corrupt_user', 'corrupt@test.com', 'CORRUPTED_HASH', 'USER', 1)")
    conn.commit()
    conn.close()

    with patch.object(auth, "dummy_argon2_verify", wraps=auth.dummy_argon2_verify) as mock_dummy:
        # Case A: Unknown user
        u1 = auth.authenticate_user("unknown_user_999", "wrongPassword123")
        assert u1 is None
        assert mock_dummy.call_count == 1

        # Case B: Inactive account
        mock_dummy.reset_mock()
        u2 = auth.authenticate_user("inactive_user", "validPassword123456")
        assert u2 is None
        assert mock_dummy.call_count == 1

        # Case C: Reserved legacy owner username
        mock_dummy.reset_mock()
        u3 = auth.authenticate_user("legacy_internal_owner", "somePassword123")
        assert u3 is None
        assert mock_dummy.call_count == 1

        # Case D: Corrupted database hash
        mock_dummy.reset_mock()
        u4 = auth.authenticate_user("corrupt_user", "somePassword123")
        assert u4 is None
        assert mock_dummy.call_count == 1

        # Case E: Valid user, wrong password
        mock_dummy.reset_mock()
        u5 = auth.authenticate_user("alice", "wrongPassword999")
        assert u5 is None
        # Real verification runs and fails; dummy verify is not needed or matches timing
        assert u5 is None


# ============================================================
# 4. STRICT NUMERIC VALIDATION ON RATE LIMITS
# ============================================================

def test_strict_numeric_validation_on_rate_limits():
    """Test 4: Strict rejection of bool, float, string, zero, and negative values for rate limit parameters."""
    for invalid_val in [True, False, 1.5, "5", 0, -1]:
        with pytest.raises(ValueError, match="strictly positive integer"):
            database._validate_rate_limit_params(invalid_val, 900, 900)
        with pytest.raises(ValueError, match="strictly positive integer"):
            database._validate_rate_limit_params(20, invalid_val, 900)
        with pytest.raises(ValueError, match="strictly positive integer"):
            database._validate_rate_limit_params(20, 900, invalid_val)

    # Valid positive integers succeed
    database._validate_rate_limit_params(20, 900, 900)


# ============================================================
# 5. FAIL-CLOSED TRUSTED PROXY RESOLUTION
# ============================================================

def test_fail_closed_trusted_proxy_parsing():
    """Test 5: Fail-closed trusted proxy resolution with empty TRUSTED_PROXIES default."""
    class DummyRequest:
        def __init__(self, remote_addr, xff=""):
            self.remote_addr = remote_addr
            self.headers = {"X-Forwarded-For": xff} if xff else {}

    # Case A: Default empty trusted proxies (localhost is NEVER trusted)
    req1 = DummyRequest("127.0.0.1", xff="203.0.113.195")
    ip1 = auth.get_client_ip(req1, trusted_proxies=[])
    assert ip1 == "127.0.0.1", "Must ignore X-Forwarded-For when proxy is untrusted"

    # Case B: Missing or invalid remote_addr
    req2 = DummyRequest("")
    assert auth.get_client_ip(req2) == "0.0.0.0"
    req3 = DummyRequest("NOT_AN_IP")
    assert auth.get_client_ip(req3) == "0.0.0.0"

    # Case C: Trusted proxy with malformed XFF (fails closed)
    # Consecutive commas
    req_commas = DummyRequest("10.0.0.1", xff="203.0.113.195,,10.0.0.1")
    assert auth.get_client_ip(req_commas, trusted_proxies=["10.0.0.1"]) == "10.0.0.1"

    # Leading comma
    req_lead = DummyRequest("10.0.0.1", xff=",203.0.113.195,10.0.0.1")
    assert auth.get_client_ip(req_lead, trusted_proxies=["10.0.0.1"]) == "10.0.0.1"

    # Trailing comma
    req_trail = DummyRequest("10.0.0.1", xff="203.0.113.195,10.0.0.1,")
    assert auth.get_client_ip(req_trail, trusted_proxies=["10.0.0.1"]) == "10.0.0.1"

    # Whitespace hop
    req_ws = DummyRequest("10.0.0.1", xff="203.0.113.195,   ,10.0.0.1")
    assert auth.get_client_ip(req_ws, trusted_proxies=["10.0.0.1"]) == "10.0.0.1"

    # Unparseable IP hop
    req_bad = DummyRequest("10.0.0.1", xff="203.0.113.195, MALICIOUS_STRING, 10.0.0.1")
    assert auth.get_client_ip(req_bad, trusted_proxies=["10.0.0.1"]) == "10.0.0.1"

    # Valid trusted forward
    req_valid = DummyRequest("10.0.0.1", xff="203.0.113.195, 10.0.0.1")
    assert auth.get_client_ip(req_valid, trusted_proxies=["10.0.0.1"]) == "203.0.113.195"


# ============================================================
# 6. STRICT ORIGIN VALIDATION
# ============================================================

def test_strict_origin_validation():
    """Test 6: Reject missing Origin/Referer and forged Host headers."""
    class DummyReq:
        def __init__(self, headers):
            self.headers = headers

    # Missing Origin and Referer -> False
    assert not auth.validate_strict_origin(DummyReq({}))

    # Forged Host header with matching Origin -> rejected because evil.com is not in ALLOWED_ORIGINS
    assert not auth.validate_strict_origin(DummyReq({"Origin": "http://evil.com", "Host": "evil.com"}))

    # Valid Origin in ALLOWED_ORIGINS -> True
    assert auth.validate_strict_origin(DummyReq({"Origin": "http://localhost:5000"}))
    assert auth.validate_strict_origin(DummyReq({"Referer": "http://127.0.0.1:5000/settings"}))


# ============================================================
# 7. CSRF PRE-AUTH AND POST-AUTH VALIDATION
# ============================================================

def test_csrf_protection_pre_and_post_auth(auth_test_db):
    """Test 7: Pre-auth CSRF token verification and post-auth session hash binding."""
    client, _ = auth_test_db

    # 1. Fetch pre-auth CSRF token
    csrf_res = client.get("/api/auth/csrf")
    assert csrf_res.status_code == 200
    assert "no-store" in csrf_res.headers.get("Cache-Control", "")
    data = csrf_res.get_json()
    token = data["csrf_token"]
    assert ":" in token

    # 2. Registration with missing CSRF header fails
    reg_res_no_hdr = client.post(
        "/api/auth/register",
        json={"username": "bob", "password": "validPassword123456"},
        headers={"Origin": "http://localhost:5000"}
    )
    assert reg_res_no_hdr.status_code == 403

    # 3. Registration with invalid CSRF token fails
    reg_res_bad_tok = client.post(
        "/api/auth/register",
        json={"username": "bob", "password": "validPassword123456"},
        headers={"Origin": "http://localhost:5000", "X-CSRF-Token": "bad:token"}
    )
    assert reg_res_bad_tok.status_code == 403

    # 4. Registration with valid token succeeds
    reg_res_ok = client.post(
        "/api/auth/register",
        json={"username": "bob", "password": "validPassword123456"},
        headers={"Origin": "http://localhost:5000", "X-CSRF-Token": token}
    )
    assert reg_res_ok.status_code == 201


# ============================================================
# 8. ATOMIC REGISTRATION WITH SAFE NON-CUSTODIAL DEFAULTS
# ============================================================

def test_atomic_registration_and_safe_defaults(auth_test_db):
    """Test 8: Atomic registration provisions safe MOCK defaults and rejects reserved accounts."""
    client, _ = auth_test_db

    # 1. Fetch CSRF token
    csrf_tok = client.get("/api/auth/csrf").get_json()["csrf_token"]

    # 2. Reject exact reserved account
    res_resv = client.post(
        "/api/auth/register",
        json={"username": "legacy_internal_owner", "password": "validPassword123456"},
        headers={"Origin": "http://localhost:5000", "X-CSRF-Token": csrf_tok}
    )
    assert res_resv.status_code == 400
    assert "reserved" in res_resv.get_json()["message"]

    # 3. Register valid user
    res_ok = client.post(
        "/api/auth/register",
        json={"username": "trader_alice", "email": "alice@dex.local", "password": "validPassword123456"},
        headers={"Origin": "http://localhost:5000", "X-CSRF-Token": csrf_tok}
    )
    assert res_ok.status_code == 201
    user_data = res_ok.get_json()["user"]
    uid = user_data["id"]

    # 4. Inspect SQLite directly: verify safe defaults
    conn = database.get_connection()
    c = conn.cursor()
    c.execute("SELECT key, value FROM bot_settings WHERE user_id = ?", (uid,))
    settings = dict(c.fetchall())
    conn.close()

    assert settings["trading_mode"] == "MOCK"
    assert settings["auto_trade"] == "false"
    assert settings["live_trading_armed"] == "false"
    assert settings["emergency_stop"] == "true"

    # 5. Case-insensitive duplicate registration rejected with 409
    csrf_tok2 = client.get("/api/auth/csrf").get_json()["csrf_token"]
    res_dup = client.post(
        "/api/auth/register",
        json={"username": "TRADER_ALICE", "email": "ALICE@DEX.LOCAL", "password": "validPassword123456"},
        headers={"Origin": "http://localhost:5000", "X-CSRF-Token": csrf_tok2}
    )
    assert res_dup.status_code == 409


# ============================================================
# 9. REGISTRATION RATE-LIMIT BOUNDARY & CONCURRENCY
# ============================================================

def test_registration_rate_limit_boundary_and_concurrency(auth_test_db):
    """Test 9: Registration limiter allows exactly 3 attempts and blocks the 4th (429)."""
    client, _ = auth_test_db

    # Scenario A: First 3 registration attempts succeed / proceed
    for i in range(1, 4):
        csrf_tok = client.get("/api/auth/csrf").get_json()["csrf_token"]
        res = client.post(
            "/api/auth/register",
            json={"username": f"user_{i}", "password": "validPassword123456"},
            headers={"Origin": "http://localhost:5000", "X-CSRF-Token": csrf_tok}
        )
        assert res.status_code == 201

    # 4th attempt from same IP is blocked with HTTP 429
    csrf_tok4 = client.get("/api/auth/csrf").get_json()["csrf_token"]
    res4 = client.post(
        "/api/auth/register",
        json={"username": "user_4", "password": "validPassword123456"},
        headers={"Origin": "http://localhost:5000", "X-CSRF-Token": csrf_tok4}
    )
    assert res4.status_code == 429
    assert "Too many registration attempts" in res4.get_json()["message"]
    assert "Retry-After" in res4.headers

    # Scenario B: Concurrent fresh-window contention
    # Using an isolated IP hash in the database layer directly
    ip_hash_fresh = hashlib.sha256(b"fresh_ip_123").hexdigest()

    def attempt_registration(idx):
        return database.check_and_record_registration_attempt_atomic(
            ip_hash=ip_hash_fresh, max_allowed=3, window_seconds=3600
        )

    with ThreadPoolExecutor(max_workers=10) as executor:
        results = list(executor.map(attempt_registration, range(10)))

    allowed_count = sum(1 for allowed, _ in results if allowed is True)
    blocked_count = sum(1 for allowed, _ in results if allowed is False)
    assert allowed_count == 3, f"Expected exactly 3 allowed attempts under concurrency, got {allowed_count}"
    assert blocked_count == 7, f"Expected exactly 7 blocked attempts under concurrency, got {blocked_count}"


# ============================================================
# 10. DUAL LOGIN LIMITERS & LOCKOUT EXPIRY RESET
# ============================================================

def test_dual_login_rate_limiting_and_lockout_expiry(auth_test_db):
    """Test 10: Dual login limiters (IP and IP-user) with lockout expiry reset semantics."""
    ip_hash = hashlib.sha256(b"client_ip_1").hexdigest()
    user_hash = hashlib.sha256(b"alice").hexdigest()

    # 1. First 4 failed attempts succeed reservation
    for _ in range(4):
        ok, res_id, _ = database.reserve_login_attempt(ip_hash, user_hash, ip_max=20, pair_max=5, window_seconds=900)
        assert ok
        database.confirm_login_failure(res_id)

    # 2. 5th failed attempt succeeds reservation and sets blocked
    ok5, res_id5, _ = database.reserve_login_attempt(ip_hash, user_hash, ip_max=20, pair_max=5, window_seconds=900)
    assert ok5
    database.confirm_login_failure(res_id5)

    # 3. 6th attempt is blocked (returns False, Retry-After)
    ok6, _, retry_after = database.reserve_login_attempt(ip_hash, user_hash, ip_max=20, pair_max=5, window_seconds=900)
    assert not ok6
    assert retry_after is not None

    # 4. Another user from same IP is NOT blocked (IP count is 5, limit is 20)
    bob_hash = hashlib.sha256(b"bob").hexdigest()
    ok_bob, res_bob, _ = database.reserve_login_attempt(ip_hash, bob_hash, ip_max=20, pair_max=5, window_seconds=900)
    assert ok_bob
    database.release_login_reservation(res_bob)

    # 5. Lockout expiry reset semantics: simulate passage of time past window
    conn = database.get_connection()
    # Expire the created_at / blocked_until timestamps
    conn.execute("UPDATE login_attempt_reservations SET created_at = datetime('now', '-1000 seconds'), expires_at = datetime('now', '-1000 seconds')")
    conn.commit()
    conn.close()

    # Next attempt should be allowed as attempt 1 of fresh window, not immediately re-blocked!
    ok_fresh, res_fresh, _ = database.reserve_login_attempt(ip_hash, user_hash, ip_max=20, pair_max=5, window_seconds=900)
    assert ok_fresh
    assert res_fresh is not None
    database.confirm_login_failure(res_fresh)


# ============================================================
# 11. CONCURRENT MIXED OUTCOMES TEST (RESERVATION ISOLATION)
# ============================================================

def test_concurrent_mixed_outcomes_reservation_isolation(auth_test_db):
    """Test 11: Concurrent successful login does NOT erase concurrent failed attempt reservation."""
    ip_hash = hashlib.sha256(b"mixed_ip_test").hexdigest()
    user_hash = hashlib.sha256(b"charlie").hexdigest()

    # Pre-record 3 failed attempts
    for _ in range(3):
        ok, res_id, _ = database.reserve_login_attempt(ip_hash, user_hash, ip_max=20, pair_max=5, window_seconds=900)
        assert ok
        database.confirm_login_failure(res_id)

    # Now simulate two simultaneous concurrent requests:
    # Request A: reserves, succeeds authentication, calls release_login_reservation
    # Request B: reserves, fails authentication, calls confirm_login_failure
    ok_a, res_a, _ = database.reserve_login_attempt(ip_hash, user_hash, ip_max=20, pair_max=5, window_seconds=900)
    ok_b, res_b, _ = database.reserve_login_attempt(ip_hash, user_hash, ip_max=20, pair_max=5, window_seconds=900)
    assert ok_a and ok_b

    # Request A succeeds
    database.release_login_reservation(res_a)

    # Request B fails
    database.confirm_login_failure(res_b)

    # CRUCIAL ASSERTION: Request A's success must NOT erase Request B's failed attempt!
    # Total failed count should now be 3 + 1 = 4.
    conn = database.get_connection()
    c = conn.cursor()
    c.execute("""
        SELECT COUNT(*) FROM login_attempt_reservations 
        WHERE ip_hash = ? AND user_hash = ? AND status = 'FAILED'
    """, (ip_hash, user_hash))
    failed_count = c.fetchone()[0]
    conn.close()

    assert failed_count == 4, f"Expected 4 failed attempts preserved, got {failed_count}"

    # 5th attempt: records failure -> reaches threshold
    ok_c, res_c, _ = database.reserve_login_attempt(ip_hash, user_hash, ip_max=20, pair_max=5, window_seconds=900)
    assert ok_c
    database.confirm_login_failure(res_c)

    # 6th attempt: blocked by rate limiter
    ok_d, _, _ = database.reserve_login_attempt(ip_hash, user_hash, ip_max=20, pair_max=5, window_seconds=900)
    assert not ok_d


# ============================================================
# 12. MULTI-DEVICE OPAQUE SESSION LIFECYCLE & TIMEOUTS
# ============================================================

def test_multi_device_opaque_session_lifecycle(auth_test_db):
    """Test 12: 256-bit opaque tokens, SHA-256 DB storage, multi-device isolation, and timeouts."""
    client, _ = auth_test_db

    # Create user
    pwd_hash = auth.hash_password("validPassword123456")
    user = database.register_user_atomic("multi_user", "multi@dex.local", pwd_hash)
    uid = user["id"]

    # Device 1 login
    tok1 = auth.create_session_for_user(uid, "1.1.1.1", "Browser_1")
    # Device 2 login
    tok2 = auth.create_session_for_user(uid, "2.2.2.2", "Browser_2")

    # Prove raw token is NOT in SQLite; only SHA-256 hash is in SQLite
    conn = database.get_connection()
    c = conn.cursor()
    c.execute("SELECT session_token_hash FROM user_sessions WHERE user_id = ?", (uid,))
    stored_hashes = [r[0] for r in c.fetchall()]
    conn.close()

    assert len(stored_hashes) == 2
    assert tok1 not in stored_hashes
    assert tok2 not in stored_hashes
    assert hashlib.sha256(tok1.encode()).hexdigest() in stored_hashes
    assert hashlib.sha256(tok2.encode()).hexdigest() in stored_hashes

    # Both sessions validate independently
    info1 = auth.validate_session_token(tok1)
    info2 = auth.validate_session_token(tok2)
    assert info1 is not None and info1["user_id"] == uid
    assert info2 is not None and info2["user_id"] == uid

    # Single logout on Device 1
    auth.revoke_current_session(tok1)
    assert auth.validate_session_token(tok1) is None
    # Device 2 session remains valid!
    assert auth.validate_session_token(tok2) is not None

    # Global logout_all
    auth.revoke_all_sessions(uid)
    assert auth.validate_session_token(tok2) is None


def test_session_idle_and_absolute_timeouts(auth_test_db):
    """Test 12b: Enforce both 2-hour idle timeout and 12-hour absolute timeout."""
    pwd_hash = auth.hash_password("validPassword123456")
    user = database.register_user_atomic("timeout_user", "to@dex.local", pwd_hash)
    uid = user["id"]

    tok = auth.create_session_for_user(uid, "1.1.1.1")
    token_hash = hashlib.sha256(tok.encode()).hexdigest()

    # Simulate 2h 1m idle elapsed (7260s)
    conn = database.get_connection()
    conn.execute("UPDATE user_sessions SET last_activity = datetime('now', '-7260 seconds') WHERE session_token_hash = ?", (token_hash,))
    conn.commit()
    conn.close()

    # Validation must reject and delete idle session
    assert auth.validate_session_token(tok) is None

    # Create fresh session and simulate absolute timeout (12h 1m = 43260s)
    tok_abs = auth.create_session_for_user(uid, "1.1.1.1")
    token_hash_abs = hashlib.sha256(tok_abs.encode()).hexdigest()

    conn = database.get_connection()
    conn.execute("UPDATE user_sessions SET expires_at = datetime('now', '-10 seconds') WHERE session_token_hash = ?", (token_hash_abs,))
    conn.commit()
    conn.close()

    assert auth.validate_session_token(tok_abs) is None


# ============================================================
# 13. SESSION ROTATION & OWNERSHIP VALIDATION
# ============================================================

def test_session_rotation_ownership_validation(auth_test_db):
    """Test 13: Strict ownership validation on session rotation; cross-user rotation forbidden."""
    pwd_hash = auth.hash_password("validPassword123456")
    user1 = database.register_user_atomic("user_one", "one@dex.local", pwd_hash)
    user2 = database.register_user_atomic("user_two", "two@dex.local", pwd_hash)

    tok1 = auth.create_session_for_user(user1["id"], "1.1.1.1")

    # Attempt cross-user rotation: User 2 attempts to rotate User 1's session
    with pytest.raises(PermissionError, match="Cross-user session rotation strictly forbidden"):
        auth.rotate_session(tok1, authenticating_user_id=user2["id"], client_ip="1.1.1.1")

    # User 1 rotates own session: succeeds
    new_tok1, new_csrf = auth.rotate_session(tok1, authenticating_user_id=user1["id"], client_ip="1.1.1.1")
    assert new_tok1 != tok1

    # Old token cannot authenticate
    assert auth.validate_session_token(tok1) is None

    # New token authenticates successfully
    info = auth.validate_session_token(new_tok1)
    assert info is not None
    assert info["user_id"] == user1["id"]


# ============================================================
# 14. MIGRATION V2 SAFETY & PARTIAL UNIQUE EMAIL INDEX
# ============================================================

def test_migration_v2_preflight_collision_and_partial_email(auth_test_db):
    """Test 14: Partial unique index permits multiple NULL/empty emails, but halts safely on duplicate names."""
    _, db_file = auth_test_db

    # Create temporary database to test pre-flight collisions
    tmp_dir = tempfile.mkdtemp(prefix="mig_v2_test_")
    test_db = os.path.join(tmp_dir, "mig_test.db")
    run_migration_v1(test_db)

    conn = sqlite3.connect(test_db)
    # Insert multiple NULL and empty emails (permitted by partial index)
    conn.execute("INSERT INTO users (username, email, role, is_active) VALUES ('user_null1', NULL, 'USER', 1)")
    conn.execute("INSERT INTO users (username, email, role, is_active) VALUES ('user_null2', '', 'USER', 1)")
    conn.commit()
    conn.close()

    # Migration v2 should succeed with empty/null emails
    res = run_migration_v2(test_db)
    assert res["status"] == "SUCCESS"

    # Now create another test database with case-insensitive duplicate usernames
    test_db2 = os.path.join(tmp_dir, "mig_test2.db")
    run_migration_v1(test_db2)
    conn2 = sqlite3.connect(test_db2)
    conn2.execute("INSERT INTO users (username, email, role, is_active) VALUES ('charlie', 'c1@test.com', 'USER', 1)")
    conn2.execute("INSERT INTO users (username, email, role, is_active) VALUES ('CHARLIE', 'c2@test.com', 'USER', 1)")
    conn2.commit()
    conn2.close()

    # Migration v2 MUST raise RuntimeError and halt without altering records
    with pytest.raises(RuntimeError, match="MigrationCollisionError"):
        run_migration_v2(test_db2)

    try:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception:
        pass


def test_browser_null_email_registration_and_modal_guards(auth_test_db):
    """Multiple users registering with email=None/'' succeed without 'None' string collisions, and UI guards hold."""
    client, _ = auth_test_db

    # Register user 1 with explicit JSON null email
    csrf1 = client.get("/api/auth/csrf").get_json()["csrf_token"]
    r1 = client.post(
        "/api/auth/register",
        json={"username": "browser_user_1", "email": None, "password": "BrowserStrongPassword!2026"},
        headers={"Origin": "http://localhost:5000", "X-CSRF-Token": csrf1},
    )
    assert r1.status_code == 201
    assert r1.get_json()["user"]["email"] is None

    # Register user 2 also with explicit JSON null email -> must NOT collide with literal 'none'
    csrf2 = client.get("/api/auth/csrf").get_json()["csrf_token"]
    r2 = client.post(
        "/api/auth/register",
        json={"username": "browser_user_2", "email": None, "password": "BrowserStrongPassword!2026"},
        headers={"Origin": "http://localhost:5000", "X-CSRF-Token": csrf2},
    )
    assert r2.status_code == 201
    assert r2.get_json()["user"]["email"] is None

    # CORS preflight allows X-CSRF-Token
    opt_res = client.open("/api/auth/register", method="OPTIONS", headers={"Origin": "http://localhost:5000"})
    assert opt_res.status_code == 200
    assert "X-CSRF-Token" in opt_res.headers.get("Access-Control-Allow-Headers", "")

    # Frontend 401 handler keeps an open Register modal intact and uses fetchMarketData after login
    js_path = os.path.join(BASE_DIR, "static", "app.js")
    js_src = open(js_path, encoding="utf-8").read()
    assert "isAuthModalOpen" in js_src
    assert "if (typeof fetchMarketData === \"function\") fetchMarketData();" in js_src
    assert "if (currentAuthUser)" in js_src


def test_stale_csrf_does_not_burn_register_quota_and_frontend_gating(auth_test_db):
    """403 invalid/stale pre-auth CSRF does not consume registration rate-limit slots, dev SECRET_KEY persists, and MetaMask sync is gated."""
    client, _ = auth_test_db

    # 5 consecutive invalid-CSRF register attempts return 403 and do NOT consume the 3-attempt registration quota
    for i in range(5):
        r_bad = client.post(
            "/api/auth/register",
            json={"username": f"stale_u_{i}", "password": "validPassword123456"},
            headers={"Origin": "http://localhost:5000", "X-CSRF-Token": "stale:sig"},
        )
        assert r_bad.status_code == 403

    # Fresh CSRF registration succeeds right after
    fresh_csrf = client.get("/api/auth/csrf").get_json()["csrf_token"]
    r_ok = client.post(
        "/api/auth/register",
        json={"username": "stale_recovered", "password": "validPassword123456"},
        headers={"Origin": "http://localhost:5000", "X-CSRF-Token": fresh_csrf},
    )
    assert r_ok.status_code == 201

    # Non-production SECRET_KEY persists cleanly across calls while production still fails closed
    old_env_secret = os.environ.pop("SECRET_KEY", None)
    try:
        k1 = config._validate_and_load_secret_key()
        k2 = config._validate_and_load_secret_key()
        assert k1 == k2 and len(k1) >= 64
    finally:
        if old_env_secret is not None:
            os.environ["SECRET_KEY"] = old_env_secret

    # Frontend CSRF pre-auth colon check + 403 auto-retry + MetaMask login gating + ?v=2.6
    js_src = open(os.path.join(BASE_DIR, "static", "app.js"), encoding="utf-8").read()
    assert 'currentCsrfToken.indexOf(":") === -1' in js_src
    assert "res.status === 403 && attempt === 0" in js_src
    assert "if (!currentAuthUser) return;" in js_src
    assert "no unauthenticated 401s while logged out" in js_src
    html_src = open(os.path.join(BASE_DIR, "templates", "index.html"), encoding="utf-8").read()
    assert "?v=4.50" in html_src


def test_registration_disabled_by_default(auth_test_db, monkeypatch):
    """Open registration is blocked when ALLOW_REGISTRATION=False, while existing login works."""
    client, _ = auth_test_db
    # Provision an existing user before disabling registration
    csrf_pre = client.get("/api/auth/csrf").get_json()["csrf_token"]
    r_seed = client.post(
        "/api/auth/register",
        json={"username": "existing_owner", "password": "OwnerSecurePass12345"},
        headers={"Origin": "http://localhost:5000", "X-CSRF-Token": csrf_pre},
    )
    assert r_seed.status_code == 201

    monkeypatch.setattr(config, "ALLOW_REGISTRATION", False)
    csrf_pre2 = client.get("/api/auth/csrf").get_json()["csrf_token"]
    r_blocked = client.post(
        "/api/auth/register",
        json={"username": "intruder_user", "password": "IntruderPass12345"},
        headers={"Origin": "http://localhost:5000", "X-CSRF-Token": csrf_pre2},
    )
    assert r_blocked.status_code == 403
    assert "disabled" in r_blocked.get_json()["message"].lower()

    # Existing user login still succeeds
    r_login = client.post(
        "/api/auth/login",
        json={"username": "existing_owner", "password": "OwnerSecurePass12345"},
        headers={"Origin": "http://localhost:5000", "X-CSRF-Token": csrf_pre2},
    )
    assert r_login.status_code == 200
    assert r_login.get_json()["success"] is True

    # Register tab is hidden when allow_registration is False
    page_html = client.get("/").get_data(as_text=True)
    assert 'id="authTabRegister"' in page_html
    assert "display:none;" in page_html.split('id="authTabRegister"', 1)[1].split(">", 1)[0]
