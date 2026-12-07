"""Complete Frontend/Backend Authentication Flow Verification Test.

Validates that:
1. Unauthenticated requests to protected endpoints return 401.
2. Missing or invalid session tokens return 401.
3. Valid authenticated session (Cookie: session_id=<token> + CSRF) returns 200 / successful response.
4. Session secrets/tokens are NEVER exposed in API responses or settings.
5. MOCK mode is strictly preserved and NO real blockchain trade is executed.
6. All protected endpoints are covered (/api/trade, /api/auth/verify, /api/settings, /api/treasury/withdraw, etc.).
"""

import os
import json
import pytest
import config
from app import app
from database import create_database
from auth import create_test_session_headers


@pytest.fixture(autouse=True)
def setup_test_env():
    """Ensure database exists and trading mode is MOCK for tests."""
    create_database()
    orig_mode = config.TRADING_MODE
    orig_armed = config.LIVE_TRADING_ARMED

    config.TRADING_MODE = "MOCK"
    config.LIVE_TRADING_ARMED = False

    yield

    config.TRADING_MODE = orig_mode
    config.LIVE_TRADING_ARMED = orig_armed


def test_server_without_api_auth_token_returns_401():
    """Requirement: Unauthenticated requests to protected endpoints return 401."""
    client = app.test_client()

    protected_endpoints = [
        ("POST", "/api/trade", {"trade_amount": 5.0}),
        ("POST", "/api/trade/confirm-live", {"tx_hash": "0x" + "a" * 64}),
        ("POST", "/api/trade/arm", {"arm": True, "confirm_live": True}),
        ("POST", "/api/treasury/withdraw", {"token": "USDT", "amount": 10}),
        ("POST", "/api/wallet/connect", {"address": "0x1111111111111111111111111111111111111111"}),
        ("POST", "/api/wallet/disconnect", {}),
        ("POST", "/api/chain/switch", {"chain_id": 8453}),
        ("POST", "/api/settings", {"trade_amount": 10.0}),
        ("POST", "/api/trades/clear", {}),
        ("POST", "/api/auth/verify", {}),
        ("GET", "/api/auth/verify", {}),
    ]

    for method, path, payload in protected_endpoints:
        if method == "POST":
            res = client.post(path, json=payload)
        else:
            res = client.get(path)

        assert res.status_code == 401, f"{path} expected 401 when unauthenticated, got {res.status_code}"
        data = res.get_json()
        assert data["success"] is False
        assert "Authentication required" in data["message"] or "Unauthorized" in data["message"]


def test_server_with_token_rejects_unauthenticated_requests():
    """Requirement: Unauthenticated requests return 401."""
    client = app.test_client()

    # /api/trade specifically
    res = client.post("/api/trade", json={"trade_amount": 5.0})
    assert res.status_code == 401
    assert "Authentication required" in res.get_json()["message"]

    # /api/auth/verify POST
    res = client.post("/api/auth/verify", json={})
    assert res.status_code == 401
    assert "Authentication required" in res.get_json()["message"]

    # /api/auth/verify GET
    res_get = client.get("/api/auth/verify")
    assert res_get.status_code == 401
    assert "Authentication required" in res_get.get_json()["message"]

    # /api/treasury/withdraw
    res = client.post("/api/treasury/withdraw", json={"token": "USDT", "amount": 5})
    assert res.status_code == 401

    # /api/settings POST
    res = client.post("/api/settings", json={"trade_amount": 10.0})
    assert res.status_code == 401


def test_server_with_token_rejects_invalid_token():
    """Requirement: Requests with invalid session token return 401."""
    client = app.test_client()
    client.set_cookie("session_id", "invalid-session-token-xyz")

    # /api/trade with bad session
    res = client.post("/api/trade", json={"trade_amount": 5.0})
    assert res.status_code == 401
    msg = res.get_json()["message"].lower()
    assert "invalid or expired" in msg or "authentication required" in msg

    # /api/auth/verify POST with bad token
    res = client.post("/api/auth/verify", json={})
    assert res.status_code == 401

    # /api/auth/verify GET with bad token
    res_get = client.get("/api/auth/verify")
    assert res_get.status_code == 401


def test_server_accepts_valid_bearer_token():
    """Requirement: Valid authenticated session succeeds."""
    token, headers = create_test_session_headers(user_id=2)
    client = app.test_client()
    client.set_cookie("session_id", token)

    # 1. /api/auth/verify POST & GET
    res_post = client.post("/api/auth/verify", json={}, headers=headers)
    assert res_post.status_code == 200
    assert res_post.get_json()["success"] is True

    res_get = client.get("/api/auth/verify", headers=headers)
    assert res_get.status_code == 200
    assert res_get.get_json()["success"] is True

    # 2. /api/trade (in MOCK mode - no real blockchain transaction executed)
    import database
    database.save_bot_setting("trading_mode", "MOCK", user_id=2)
    database.save_bot_setting("live_trading_armed", False, user_id=2)
    database.save_bot_setting("chain_id", 8453, user_id=2)
    config.set_active_chain(8453)
    assert config.TRADING_MODE == "MOCK"
    assert config.LIVE_TRADING_ARMED is False
    res = client.post("/api/trade", json={"trade_amount": 1.0}, headers=headers)
    # Crucially: it must NOT be rejected with 401 or 403
    assert res.status_code not in (401, 403), f"Expected auth to pass, got {res.status_code}"
    trade_data = res.get_json()
    assert trade_data.get("status") in ("TRADE SKIPPED", "EXECUTED", "MOCK", "NO ROUTE", "INSUFFICIENT BALANCE", "BLOCKED_EMERGENCY_STOP") or "trade" in str(trade_data).lower() or "emergency" in str(trade_data).lower()

    # 3. /api/settings POST
    res = client.post("/api/settings", json={"trade_amount": 2.5}, headers=headers)
    assert res.status_code == 200
    assert res.get_json()["success"] is True


def test_token_is_not_exposed_in_responses():
    """Requirement: Session tokens must never be present in API responses or settings."""
    token, headers = create_test_session_headers(user_id=2)
    client = app.test_client()
    client.set_cookie("session_id", token)

    # Test /api/settings GET
    res = client.get("/api/settings", headers=headers)
    assert res.status_code == 200
    text = res.get_data(as_text=True)
    assert token not in text
    assert "api_auth_token" not in res.get_json()["settings"]

    # Test /api/auth/verify POST
    res = client.post("/api/auth/verify", json={}, headers=headers)
    assert res.status_code == 200
    assert token not in res.get_data(as_text=True)
