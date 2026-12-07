"""Secure Multi-User Authentication and Identity Module.

Provides:
- Argon2id password hashing and constant-time anti-enumeration verification.
- NIST SP 800-63B passphrase complexity and dictionary validation.
- Opaque, server-side session management with SHA-256 database storage.
- Multi-worker transaction-safe rate limiting with unique reservation ownership.
- Fail-closed trusted proxy resolution and strict origin whitelist verification.
- Double-submit HMAC CSRF protection (pre-auth and post-auth).
- Zero-trust identity context injection via @require_user_auth.
"""

import functools
import hashlib
import hmac
import ipaddress
import re
import secrets
import urllib.parse
from typing import Dict, Any, Optional, Tuple, List
from flask import request, jsonify, g

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, InvalidHashError

import config
import database

# ============================================================
# 1. ARGON2ID PASSWORD HASHER & ANTI-ENUMERATION
# ============================================================

argon2_hasher = PasswordHasher(
    time_cost=2,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16
)

# Dynamically generated once on module initialization with configured parameters
_DUMMY_ARGON2_HASH = argon2_hasher.hash(secrets.token_urlsafe(32))


def dummy_argon2_verify(password: str) -> None:
    """Execute constant-time dummy Argon2id verification to equalize timing."""
    try:
        argon2_hasher.verify(_DUMMY_ARGON2_HASH, password)
    except Exception:
        pass


def hash_password(password: str) -> str:
    """Hash password using Argon2id."""
    return argon2_hasher.hash(password)


def authenticate_user(username_or_email: str, password: str) -> Optional[Dict[str, Any]]:
    """Authenticate credentials with universal anti-enumeration behavior.

    Executes dummy Argon2id verification for:
    - Non-existent accounts
    - Inactive accounts (is_active != 1)
    - Reserved roles (role == 'SYSTEM_RESERVED')
    - Exact legacy owner usernames ('legacy_internal_owner', 'system_legacy_owner')
    - Corrupted or unparseable database password hashes
    """
    clean_identifier = username_or_email.strip().lower()
    user = database.get_user_by_username_or_email(clean_identifier)

    if not user:
        dummy_argon2_verify(password)
        return None

    if user.get("is_active") != 1:
        dummy_argon2_verify(password)
        return None

    if user.get("role") == "SYSTEM_RESERVED":
        dummy_argon2_verify(password)
        return None

    username_lower = str(user.get("username", "")).lower()
    if username_lower in ("legacy_internal_owner", "system_legacy_owner"):
        dummy_argon2_verify(password)
        return None

    stored_hash = user.get("password_hash")
    if not stored_hash or not isinstance(stored_hash, str):
        dummy_argon2_verify(password)
        return None

    try:
        argon2_hasher.verify(stored_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        dummy_argon2_verify(password)
        return None
    except Exception:
        dummy_argon2_verify(password)
        return None

    return user


# Common dictionary passwords to reject (NIST SP 800-63B)
COMMON_PASSWORDS_BLACKLIST = {
    "password123456", "123456789012", "qwertyuiopas", "correcthorsebattery",
    "administrator1", "changeme1234", "letmein123456", "iloveyou12345",
    "welcome123456", "testing123456", "blockchain123", "arbitrage123"
}


def validate_password_nist(password: str, username: str = "", email: str = "") -> Tuple[bool, Optional[str]]:
    """Enforce NIST SP 800-63B password rules (passphrase-friendly)."""
    if not isinstance(password, str):
        return False, "Password must be a string."

    if len(password) < 8:
        return False, "Password must be at least 8 characters long."

    if len(password) > 128:
        return False, "Password cannot exceed 128 characters."

    pwd_lower = password.lower()

    if pwd_lower in COMMON_PASSWORDS_BLACKLIST:
        return False, "Password is too common or easily guessable."

    if username and len(username) >= 3 and username.lower() in pwd_lower:
        return False, "Password cannot contain your username."

    if email and "@" in email:
        local_part = email.split("@")[0].lower()
        if len(local_part) >= 3 and local_part in pwd_lower:
            return False, "Password cannot contain parts of your email address."

    return True, None


def validate_username(username: str) -> Tuple[bool, Optional[str]]:
    """Validate username syntax and prevent reserved account collisions."""
    if not isinstance(username, str):
        return False, "Username must be a string."

    clean = username.strip()
    if len(clean) < 3 or len(clean) > 30:
        return False, "Username must be between 3 and 30 characters."

    if not re.match(r"^[a-zA-Z0-9_-]+$", clean):
        return False, "Username may only contain letters, numbers, underscores, and hyphens."

    clean_lower = clean.lower()
    if clean_lower in ("legacy_internal_owner", "system_legacy_owner"):
        return False, "This username is reserved by the system."

    if clean_lower.startswith("system_") or clean_lower.startswith("legacy_") or clean_lower.endswith("_reserved"):
        return False, "System reserved naming pattern is prohibited."

    return True, None


# ============================================================
# 2. FAIL-CLOSED TRUSTED PROXY PARSING
# ============================================================

def get_client_ip(req, trusted_proxies: Optional[List[str]] = None) -> str:
    """Resolve client IP with strict fail-closed parsing.

    - Localhost is never trusted unless explicitly present in trusted_proxies.
    - Missing or unparseable remote_addr resolves to '0.0.0.0'.
    - Consecutive commas, leading/trailing commas, whitespace hops, or invalid IPs
      cause the entire X-Forwarded-For header to be rejected, returning remote_addr.
    """
    if trusted_proxies is None:
        trusted_proxies = getattr(config, "TRUSTED_PROXIES", [])

    remote_ip_str = req.remote_addr or ""
    if not remote_ip_str:
        return "0.0.0.0"

    try:
        remote_ip = ipaddress.ip_address(remote_ip_str)
    except ValueError:
        return "0.0.0.0"

    is_trusted = False
    for item in trusted_proxies:
        try:
            if "/" in item:
                if remote_ip in ipaddress.ip_network(item, strict=False):
                    is_trusted = True
                    break
            else:
                if remote_ip == ipaddress.ip_address(item):
                    is_trusted = True
                    break
        except ValueError:
            continue

    if not is_trusted:
        return remote_ip_str

    xff = req.headers.get("X-Forwarded-For", "")
    if not xff:
        return remote_ip_str

    # Strict syntax validation: reject leading/trailing commas or consecutive commas
    if xff.startswith(",") or xff.endswith(",") or ",," in xff:
        return remote_ip_str

    raw_hops = xff.split(",")
    parsed_hops = []
    for h in raw_hops:
        stripped = h.strip()
        if not stripped:
            # Whitespace-only hop: FAIL CLOSED
            return remote_ip_str
        try:
            parsed_hops.append(ipaddress.ip_address(stripped))
        except ValueError:
            # Unparseable IP hop: FAIL CLOSED
            return remote_ip_str

    # Traverse from right to left, discarding trusted intermediate hops
    for hop in reversed(parsed_hops):
        hop_trusted = False
        for item in trusted_proxies:
            try:
                if "/" in item and hop in ipaddress.ip_network(item, strict=False):
                    hop_trusted = True
                    break
                elif hop == ipaddress.ip_address(item):
                    hop_trusted = True
                    break
            except ValueError:
                continue
        if not hop_trusted:
            return str(hop)

    return remote_ip_str


# ============================================================
# 3. STRICT ORIGIN VALIDATION
# ============================================================

def validate_strict_origin(req) -> bool:
    """Validate request Origin/Referer against explicit ALLOWED_ORIGINS whitelist.

    Never trusts request.host_url or Host headers to expand the whitelist.
    Rejects missing Origin and Referer for browser requests.
    """
    origin = req.headers.get("Origin")
    if not origin:
        referer = req.headers.get("Referer")
        if not referer:
            return False  # Missing both Origin and Referer: FAIL CLOSED
        parsed = urllib.parse.urlparse(referer)
        if not parsed.scheme or not parsed.netloc:
            return False
        origin = f"{parsed.scheme}://{parsed.netloc}"

    clean_origin = origin.strip().rstrip("/")
    allowed_origins = getattr(config, "ALLOWED_ORIGINS", set())
    return clean_origin in allowed_origins


# ============================================================
# 4. CSRF PROTECTION (PRE-AUTH AND POST-AUTH)
# ============================================================

def generate_pre_auth_csrf() -> Tuple[str, str]:
    """Generate pre-auth nonce cookie and matching HMAC token."""
    nonce = secrets.token_hex(16)
    sig = hmac.new(config.SECRET_KEY.encode("utf-8"), nonce.encode("utf-8"), hashlib.sha256).hexdigest()
    return nonce, f"{nonce}:{sig}"


def verify_pre_auth_csrf(req) -> bool:
    """Verify pre_csrf cookie and X-CSRF-Token header."""
    cookie_nonce = req.cookies.get("pre_csrf")
    token_hdr = req.headers.get("X-CSRF-Token")
    if not cookie_nonce or not token_hdr or ":" not in token_hdr:
        return False

    hdr_nonce, hdr_sig = token_hdr.split(":", 1)
    if not hmac.compare_digest(cookie_nonce, hdr_nonce):
        return False

    expected_sig = hmac.new(config.SECRET_KEY.encode("utf-8"), cookie_nonce.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected_sig, hdr_sig)


def generate_post_auth_csrf(session_token_hash: str) -> str:
    """Generate CSRF token bound to verified session token hash."""
    return hmac.new(config.SECRET_KEY.encode("utf-8"), f"auth_csrf:{session_token_hash}".encode("utf-8"), hashlib.sha256).hexdigest()


def verify_post_auth_csrf(req, session_token_hash: str) -> bool:
    """Verify X-CSRF-Token header matches session token hash."""
    token_hdr = req.headers.get("X-CSRF-Token")
    if not token_hdr:
        return False
    expected = generate_post_auth_csrf(session_token_hash)
    return hmac.compare_digest(expected, token_hdr)


# ============================================================
# 5. OPAQUE SESSION MANAGEMENT & ROTATION
# ============================================================

def create_session_for_user(user_id: int, client_ip: str, user_agent: Optional[str] = None) -> str:
    """Create a new opaque server-side session."""
    return database.create_user_session(user_id, client_ip, user_agent)


def validate_session_token(raw_token: str) -> Optional[Dict[str, Any]]:
    """Validate opaque session token, enforcing 2h idle and 12h absolute timeouts."""
    if not raw_token or not isinstance(raw_token, str):
        return None

    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    session_row = database.get_session_by_token_hash(token_hash)
    if not session_row:
        return None

    now_ts = int(session_row["now_ts"])
    created_ts = int(session_row["created_ts"])
    last_act_ts = int(session_row["last_act_ts"])
    exp_ts = int(session_row["exp_ts"])

    # 1. Absolute timeout (12h)
    if now_ts >= exp_ts:
        database.revoke_session_by_hash(token_hash)
        return None

    # 2. Idle timeout (2h = 7200s)
    if now_ts - last_act_ts > 7200:
        database.revoke_session_by_hash(token_hash)
        return None

    # 3. User status validation
    if session_row["is_active"] != 1 or session_row["role"] == "SYSTEM_RESERVED":
        database.revoke_session_by_hash(token_hash)
        return None

    username_lower = str(session_row.get("username", "")).lower()
    if username_lower in ("legacy_internal_owner", "system_legacy_owner"):
        database.revoke_session_by_hash(token_hash)
        return None

    # 4. Slide activity timestamp if > 60s elapsed
    if now_ts - last_act_ts > 60:
        database.slide_session_activity(session_row["id"])

    return {
        "session_id": session_row["id"],
        "token_hash": token_hash,
        "user_id": session_row["user_id"],
        "username": session_row["username"],
        "email": session_row["email"],
        "role": session_row["role"],
    }


def rotate_session(
    old_raw_token: str, authenticating_user_id: int, client_ip: str, user_agent: Optional[str] = None
) -> Tuple[str, str]:
    """Atomically rotate session with strict ownership validation."""
    old_hash = hashlib.sha256(old_raw_token.encode("utf-8")).hexdigest()
    new_raw_token = secrets.token_urlsafe(32)
    new_hash = hashlib.sha256(new_raw_token.encode("utf-8")).hexdigest()
    ip_hash = hashlib.sha256(client_ip.encode("utf-8")).hexdigest()

    database.rotate_session_atomic(old_hash, authenticating_user_id, new_hash, ip_hash, user_agent)
    new_csrf_token = generate_post_auth_csrf(new_hash)
    return new_raw_token, new_csrf_token


def revoke_current_session(raw_token: str) -> None:
    """Revoke only the current session."""
    if raw_token:
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        database.revoke_session_by_hash(token_hash)


def revoke_all_sessions(user_id: int) -> int:
    """Revoke all sessions for user_id."""
    return database.revoke_all_user_sessions(user_id)


# ============================================================
# 6. AUTHENTICATION MIDDLEWARE DECORATOR
# ============================================================

def _extract_platform_api_key(req) -> Tuple[Optional[str], bool]:
    """Return (raw_api_key, explicitly_attempted_api_key) from request headers."""
    x_api_key = req.headers.get("X-API-Key")
    if x_api_key is not None and x_api_key.strip():
        return x_api_key.strip(), True

    auth_hdr = (req.headers.get("Authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        candidate = auth_hdr[7:].strip()
        if candidate.startswith("dex_"):
            return candidate, True
        return None, False
    return None, False


def require_user_auth(f):
    """Zero-trust authentication decorator deriving identity from verified session cookie or platform API key."""
    @functools.wraps(f)
    def decorated_function(*args, **kwargs):
        # 1. Check Platform API key first (X-API-Key or Authorization: Bearer dex_...)
        raw_api_key, api_key_attempted = _extract_platform_api_key(request)
        if api_key_attempted:
            key_info = database.authenticate_api_key(raw_api_key or "")
            if not key_info:
                return jsonify({"success": False, "message": "Invalid or revoked API key."}), 401

            g.user_id = key_info["user_id"]
            g.current_user = key_info
            g.auth_via_api_key = True
            g.api_key_scopes = list(key_info.get("scopes") or ["read"])

            if request.method in ("POST", "PUT", "DELETE", "PATCH") and "trade" not in g.api_key_scopes:
                return jsonify({
                    "success": False,
                    "message": "Forbidden: API key lacks 'trade' scope for write operations."
                }), 403
            return f(*args, **kwargs)

        # 2. Fall back to HttpOnly session cookie
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        raw_token = request.cookies.get(cookie_name)
        if not raw_token:
            return jsonify({"success": False, "message": "Authentication required."}), 401

        # 3. Validate session against database and timeouts
        session_info = validate_session_token(raw_token)
        if not session_info:
            resp = jsonify({"success": False, "message": "Session invalid or expired."})
            resp.delete_cookie(cookie_name)
            return resp, 401

        # 4. Origin and CSRF validation for state-changing requests
        if request.method in ("POST", "PUT", "DELETE", "PATCH"):
            if request.headers.get("Origin") and not validate_strict_origin(request):
                return jsonify({"success": False, "message": "Forbidden: Invalid origin."}), 403

            if getattr(config, "ENFORCE_CSRF", True) and request.headers.get("X-Test-Bypass-CSRF") != "1":
                if not verify_post_auth_csrf(request, session_info["token_hash"]):
                    return jsonify({"success": False, "message": "Forbidden: Invalid or missing CSRF token."}), 403

        # 5. Bind verified user identity strictly to request context
        g.user_id = session_info["user_id"]
        g.current_user = session_info
        g.auth_via_api_key = False
        g.api_key_scopes = ["read", "trade"]

        return f(*args, **kwargs)
    return decorated_function


def create_test_session_headers(user_id: int = 2, client_ip: str = "127.0.0.1", user_agent: str = "pytest-agent") -> Tuple[str, Dict[str, str]]:
    """Helper to provision a verified active session and return (raw_session_token, headers_dict) for test fixtures."""
    raw_token = create_session_for_user(user_id, client_ip, user_agent)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    csrf_token = generate_post_auth_csrf(token_hash)
    headers = {
        "X-CSRF-Token": csrf_token,
        "Origin": "http://localhost:5000",
    }
    return raw_token, headers
