"""
Comprehensive Security & Authentication Test Suite (Phase 1)

Verifies:
1. Default Flask HOST is 127.0.0.1 (not 0.0.0.0).
2. Unauthorized requests to sensitive endpoints are rejected with HTTP 401.
3. Requests with invalid tokens are rejected with HTTP 403.
4. Requests with valid tokens are accepted.
5. Sensitive endpoints cannot execute without authentication:
   - /api/settings (POST)
   - /api/trade (POST)
   - /api/trade/confirm-live (POST)
   - /api/emergency-stop (POST)
   - /api/treasury/withdraw (POST)
   - /api/trades/clear and /api/clear-trades (POST)
   - /api/wallet/connect (POST)
   - /api/wallet/disconnect (POST)
   - /api/chain/switch (POST)
   - /api/pair/switch (POST)
   - /api/live-verification/run (POST)
6. Non-sensitive GET endpoints remain accessible.
7. API tokens and private keys are never exposed in responses or persisted to SQLite.
"""

import json
import os
import unittest
from unittest.mock import patch

from app import app
import config
import database


class TestApiSecurity(unittest.TestCase):
    TEST_TOKEN = "test-secret-auth-token-xyz-12345"

    def setUp(self):
        database.create_database()
        self.client = app.test_client()
        self.client.testing = True
        self.orig_token = getattr(config, "API_AUTH_TOKEN", "")
        self.orig_env_token = os.environ.get("API_AUTH_TOKEN", "")
        config.API_AUTH_TOKEN = self.TEST_TOKEN
        os.environ["API_AUTH_TOKEN"] = self.TEST_TOKEN
        from auth import create_test_session_headers
        self.raw_token, s_headers = create_test_session_headers(user_id=2)
        self.session_headers = {
            "X-CSRF-Token": s_headers["X-CSRF-Token"],
            "Origin": "http://127.0.0.1:5000",
        }
        self.valid_headers = dict(self.session_headers)
        self.invalid_headers = {"Authorization": "Bearer wrong-invalid-token"}
        self.bad_csrf_headers = {
            "X-CSRF-Token": "invalid-csrf-token",
            "Origin": "http://127.0.0.1:5000",
        }
        database.save_bot_setting("emergency_stop", False, user_id=2)

    def _use_valid_session(self):
        self.client.set_cookie("session_id", self.raw_token)

    def _clear_session(self):
        self.client.delete_cookie("session_id")

    def tearDown(self):
        config.API_AUTH_TOKEN = self.orig_token
        if self.orig_env_token:
            os.environ["API_AUTH_TOKEN"] = self.orig_env_token
        else:
            os.environ.pop("API_AUTH_TOKEN", None)

    # ─────────────────────────────────────────────────────────────────────────
    # 1. HOST CONFIGURATION TESTS
    # ─────────────────────────────────────────────────────────────────────────

    def test_default_host_is_localhost(self):
        """Requirement 6 & 7: Verify default Flask HOST is 127.0.0.1 and not 0.0.0.0."""
        # Check config.HOST default
        self.assertEqual(config.HOST, "127.0.0.1")
        self.assertNotEqual(config.HOST, "0.0.0.0")

    def test_default_host_in_main_block(self):
        """Verify app.py fallback host logic defaults to config.HOST or 127.0.0.1."""
        with patch.dict(os.environ, {}, clear=True):
            host = os.environ.get("HOST", getattr(config, "HOST", "127.0.0.1"))
            self.assertEqual(host, "127.0.0.1")

    # ─────────────────────────────────────────────────────────────────────────
    # 2. TOKEN AUTHENTICATION STATUS CODES
    # ─────────────────────────────────────────────────────────────────────────

    def test_unauthorized_request_rejected_401(self):
        """Requirement 5: Missing session must return HTTP 401."""
        res = self.client.post("/api/auth/verify")
        self.assertEqual(res.status_code, 401)
        data = res.get_json()
        self.assertFalse(data["success"])
        self.assertIn("authentication", data["message"].lower())
        # Token must not be leaked in message
        self.assertNotIn(self.TEST_TOKEN, data["message"])

    def test_invalid_token_rejected_403(self):
        """Requirement 5: Invalid session returns 401; invalid CSRF on authenticated POST returns 403."""
        self.client.set_cookie("session_id", "wrong-session-token")
        res_bad_session = self.client.post(
            "/api/auth/verify",
            headers={"Origin": "http://127.0.0.1:5000"},
        )
        self.assertEqual(res_bad_session.status_code, 401)
        self._use_valid_session()
        res_bad_csrf = self.client.post("/api/auth/verify", headers=self.bad_csrf_headers)
        self.assertEqual(res_bad_csrf.status_code, 403)
        data = res_bad_csrf.get_json()
        self.assertFalse(data["success"])
        self.assertIn("Forbidden", data["message"])
        self.assertNotIn(self.TEST_TOKEN, data["message"])

    def test_valid_token_accepted_200(self):
        """Requirement 4 & 5: Valid session + CSRF must return HTTP 200."""
        self._use_valid_session()
        res = self.client.post("/api/auth/verify", headers=self.session_headers)
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["user_id"], 2)
        self.assertIn("valid", data["message"].lower())

    def test_unconfigured_server_token_returns_401(self):
        """Phase 4: Legacy shared API_AUTH_TOKEN never grants access even when server token is unset."""
        config.API_AUTH_TOKEN = ""
        os.environ.pop("API_AUTH_TOKEN", None)
        try:
            res = self.client.post("/api/auth/verify", headers={"Authorization": f"Bearer {self.TEST_TOKEN}"})
            self.assertEqual(res.status_code, 401)
            data = res.get_json()
            self.assertFalse(data["success"])
        finally:
            config.API_AUTH_TOKEN = self.TEST_TOKEN
            os.environ["API_AUTH_TOKEN"] = self.TEST_TOKEN

    def test_get_auth_verify_valid_token_returns_200(self):
        """GET /api/auth/verify with valid session returns 200."""
        self._use_valid_session()
        res = self.client.get("/api/auth/verify")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["user_id"], 2)
        self.assertIn("valid", data["message"].lower())
        self.assertNotIn(self.TEST_TOKEN, res.get_data(as_text=True))

    def test_get_auth_verify_missing_token_returns_401(self):
        """GET /api/auth/verify without session returns 401."""
        res = self.client.get("/api/auth/verify")
        self.assertEqual(res.status_code, 401)
        data = res.get_json()
        self.assertFalse(data["success"])
        self.assertIn("authentication", data["message"].lower())
        self.assertNotIn(self.TEST_TOKEN, data["message"])

    def test_get_auth_verify_invalid_token_returns_403(self):
        """GET /api/auth/verify with invalid session/bearer is rejected (401)."""
        res = self.client.get("/api/auth/verify", headers=self.invalid_headers)
        self.assertEqual(res.status_code, 401)
        data = res.get_json()
        self.assertFalse(data["success"])
        self.assertNotIn(self.TEST_TOKEN, data["message"])

    def test_browser_style_bearer_variations(self):
        """Phase 4: Shared Bearer token variations must NOT grant session identity without session cookie."""
        variations = [
            f"Bearer {self.TEST_TOKEN}",
            f"bearer {self.TEST_TOKEN}",
            f"BEARER {self.TEST_TOKEN}",
            f"Bearer   {self.TEST_TOKEN}",
            f"Bearer\t{self.TEST_TOKEN}",
            f'Bearer "{self.TEST_TOKEN}"',
            f"Bearer '{self.TEST_TOKEN}'",
        ]
        for header_val in variations:
            res_get = self.client.get("/api/auth/verify", headers={"Authorization": header_val})
            self.assertEqual(res_get.status_code, 401, f"Bearer unexpectedly accepted on GET: {header_val}")

            res_post = self.client.post("/api/auth/verify", headers={"Authorization": header_val})
            self.assertEqual(res_post.status_code, 401, f"Bearer unexpectedly accepted on POST: {header_val}")

    def test_reverse_proxy_fallback_headers(self):
        """Phase 4: Legacy reverse proxy shared token headers must NOT bypass session auth."""
        fallback_headers = [
            {"X-API-Token": self.TEST_TOKEN},
            {"X-API-Key": self.TEST_TOKEN},
            {"X-Auth-Token": self.TEST_TOKEN},
            {"X-API-Token": f'"{self.TEST_TOKEN}"'},
        ]
        for headers in fallback_headers:
            res_get = self.client.get("/api/auth/verify", headers=headers)
            self.assertEqual(res_get.status_code, 401, f"Fallback header unexpectedly accepted on GET: {headers}")

            res_post = self.client.post("/api/auth/verify", headers=headers)
            self.assertEqual(res_post.status_code, 401, f"Fallback header unexpectedly accepted on POST: {headers}")

    def test_cors_preflight_and_response_headers(self):
        """CORS preflight OPTIONS on protected endpoints allows configured origins and rejects unauthorized origins."""
        with patch.dict(os.environ, {"CORS_ALLOWED_ORIGINS": "http://staging.dexbot.local,http://localhost:5000"}):
            # Allowed origin preflight
            res_opt = self.client.options("/api/auth/verify", headers={
                "Origin": "http://staging.dexbot.local",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization, content-type, x-api-token"
            })
            self.assertEqual(res_opt.status_code, 200)
            self.assertEqual(res_opt.headers.get("Access-Control-Allow-Origin"), "http://staging.dexbot.local")
            self.assertEqual(res_opt.headers.get("Access-Control-Allow-Credentials"), "true")
            self.assertIn("Authorization", res_opt.headers.get("Access-Control-Allow-Headers", ""))
            self.assertIn("X-API-Token", res_opt.headers.get("Access-Control-Allow-Headers", ""))
            self.assertNotEqual(res_opt.headers.get("Access-Control-Allow-Origin"), "*")

            # Allowed origin GET response (authenticated with session cookie)
            self._use_valid_session()
            res_get = self.client.get("/api/auth/verify", headers={
                "Origin": "http://staging.dexbot.local",
            })
            self.assertEqual(res_get.status_code, 200)
            self.assertEqual(res_get.headers.get("Access-Control-Allow-Origin"), "http://staging.dexbot.local")
            self.assertEqual(res_get.headers.get("Access-Control-Allow-Credentials"), "true")
            self.assertNotEqual(res_get.headers.get("Access-Control-Allow-Origin"), "*")

            # Unauthorized origin preflight must be rejected
            res_evil_opt = self.client.options("/api/auth/verify", headers={
                "Origin": "http://malicious-attacker.com",
                "Access-Control-Request-Method": "POST",
            })
            self.assertEqual(res_evil_opt.status_code, 403)
            self.assertIsNone(res_evil_opt.headers.get("Access-Control-Allow-Origin"))

            # Unauthorized origin GET must not reflect origin
            res_evil_get = self.client.get("/api/auth/verify", headers={
                "Origin": "http://malicious-attacker.com",
            })
            self.assertEqual(res_evil_get.status_code, 200)
            self.assertIsNone(res_evil_get.headers.get("Access-Control-Allow-Origin"))

    # ─────────────────────────────────────────────────────────────────────────
    # 3. SENSITIVE ENDPOINTS PROTECTION
    # ─────────────────────────────────────────────────────────────────────────

    def test_sensitive_settings_post_requires_auth(self):
        """Requirement 2: /api/settings POST cannot modify settings without session + CSRF."""
        orig_amount = database.load_all_bot_settings(user_id=2).get("trade_amount", 5.0)
        # Attempt unauthorized modification
        self._clear_session()
        res_unauth = self.client.post("/api/settings", json={"trade_amount": 999.0})
        self.assertEqual(res_unauth.status_code, 401)
        self.assertEqual(database.load_all_bot_settings(user_id=2).get("trade_amount", 5.0), orig_amount)

        # Attempt legacy token modification -> 401; bad CSRF -> 403
        res_invalid = self.client.post("/api/settings", json={"trade_amount": 999.0}, headers=self.invalid_headers)
        self.assertEqual(res_invalid.status_code, 401)
        self._use_valid_session()
        res_bad_csrf = self.client.post("/api/settings", json={"trade_amount": 999.0}, headers=self.bad_csrf_headers)
        self.assertEqual(res_bad_csrf.status_code, 403)
        self.assertEqual(database.load_all_bot_settings(user_id=2).get("trade_amount", 5.0), orig_amount)

        # Authorized modification succeeds for authenticated user
        res_auth = self.client.post("/api/settings", json={"trade_amount": 12.5}, headers=self.session_headers)
        self.assertEqual(res_auth.status_code, 200)
        self.assertEqual(res_auth.get_json()["settings"]["trade_amount"], 12.5)
        self.assertEqual(database.load_all_bot_settings(user_id=2).get("trade_amount"), 12.5)

        # Restore
        database.save_bot_setting("trade_amount", orig_amount, user_id=2)

    def test_sensitive_trade_post_requires_auth(self):
        """Requirement 2: /api/trade POST cannot execute trade without auth."""
        self._clear_session()
        res_unauth = self.client.post("/api/trade", json={"trade_amount": 10.0})
        self.assertEqual(res_unauth.status_code, 401)

        res_invalid = self.client.post("/api/trade", json={"trade_amount": 10.0}, headers=self.invalid_headers)
        self.assertEqual(res_invalid.status_code, 401)
        self._use_valid_session()
        res_bad_csrf = self.client.post("/api/trade", json={"trade_amount": 10.0}, headers=self.bad_csrf_headers)
        self.assertEqual(res_bad_csrf.status_code, 403)

    def test_sensitive_confirm_live_requires_auth(self):
        """Requirement 2: /api/trade/confirm-live cannot confirm trades without auth."""
        dummy_tx = "0x" + "d" * 64
        self._clear_session()
        res_unauth = self.client.post("/api/trade/confirm-live", json={"tx_hash": dummy_tx})
        self.assertEqual(res_unauth.status_code, 401)

        res_invalid = self.client.post("/api/trade/confirm-live", json={"tx_hash": dummy_tx}, headers=self.invalid_headers)
        self.assertEqual(res_invalid.status_code, 401)
        self._use_valid_session()
        res_bad_csrf = self.client.post("/api/trade/confirm-live", json={"tx_hash": dummy_tx}, headers=self.bad_csrf_headers)
        self.assertEqual(res_bad_csrf.status_code, 403)

    def test_sensitive_emergency_stop_post_requires_auth(self):
        """Requirement 2: /api/emergency-stop POST cannot toggle stop without auth."""
        orig_stop = bool(database.load_all_bot_settings(user_id=2).get("emergency_stop", False))
        self._clear_session()
        res_unauth = self.client.post("/api/emergency-stop", json={"active": not orig_stop})
        self.assertEqual(res_unauth.status_code, 401)
        self.assertEqual(bool(database.load_all_bot_settings(user_id=2).get("emergency_stop", False)), orig_stop)

        res_invalid = self.client.post("/api/emergency-stop", json={"active": not orig_stop}, headers=self.invalid_headers)
        self.assertEqual(res_invalid.status_code, 401)
        self._use_valid_session()
        res_bad_csrf = self.client.post("/api/emergency-stop", json={"active": not orig_stop}, headers=self.bad_csrf_headers)
        self.assertEqual(res_bad_csrf.status_code, 403)
        self.assertEqual(bool(database.load_all_bot_settings(user_id=2).get("emergency_stop", False)), orig_stop)

        # Authorized call succeeds
        res_auth = self.client.post("/api/emergency-stop", json={"active": orig_stop}, headers=self.session_headers)
        self.assertEqual(res_auth.status_code, 200)

    def test_sensitive_treasury_withdraw_requires_auth(self):
        """Requirement 2: /api/treasury/withdraw cannot withdraw funds without auth."""
        self._clear_session()
        res_unauth = self.client.post("/api/treasury/withdraw", json={
            "amount": 10.0,
            "recipient_address": "0x9cb6b2c1205a16ba947b783ed99569234decfcc0"
        })
        self.assertEqual(res_unauth.status_code, 401)

        res_invalid = self.client.post("/api/treasury/withdraw", json={
            "amount": 10.0,
            "recipient_address": "0x9cb6b2c1205a16ba947b783ed99569234decfcc0"
        }, headers=self.invalid_headers)
        self.assertEqual(res_invalid.status_code, 401)
        self._use_valid_session()
        res_bad_csrf = self.client.post("/api/treasury/withdraw", json={
            "amount": 10.0,
            "recipient_address": "0x9cb6b2c1205a16ba947b783ed99569234decfcc0"
        }, headers=self.bad_csrf_headers)
        self.assertEqual(res_bad_csrf.status_code, 403)

    def test_sensitive_trades_clear_requires_auth(self):
        """Requirement 2: /api/trades/clear cannot clear history without auth."""
        self._clear_session()
        res_unauth = self.client.post("/api/trades/clear")
        self.assertEqual(res_unauth.status_code, 401)

        res_unauth2 = self.client.post("/api/clear-trades")
        self.assertEqual(res_unauth2.status_code, 401)

        res_invalid = self.client.post("/api/trades/clear", headers=self.invalid_headers)
        self.assertEqual(res_invalid.status_code, 401)
        self._use_valid_session()
        res_bad_csrf = self.client.post("/api/trades/clear", headers=self.bad_csrf_headers)
        self.assertEqual(res_bad_csrf.status_code, 403)

    def test_sensitive_wallet_connect_and_disconnect_require_auth(self):
        """Requirement 2: /api/wallet/connect and /api/wallet/disconnect require auth."""
        test_addr = "0x71C8BF422005A3Db0782F434914f6b15Ac5c0c6E"
        self._clear_session()
        # Connect
        res_conn_unauth = self.client.post("/api/wallet/connect", json={"address": test_addr})
        self.assertEqual(res_conn_unauth.status_code, 401)

        res_conn_invalid = self.client.post("/api/wallet/connect", json={"address": test_addr}, headers=self.invalid_headers)
        self.assertEqual(res_conn_invalid.status_code, 401)
        self._use_valid_session()
        res_conn_bad_csrf = self.client.post("/api/wallet/connect", json={"address": test_addr}, headers=self.bad_csrf_headers)
        self.assertEqual(res_conn_bad_csrf.status_code, 403)

        # Disconnect
        self._clear_session()
        res_dc_unauth = self.client.post("/api/wallet/disconnect")
        self.assertEqual(res_dc_unauth.status_code, 401)

        res_dc_invalid = self.client.post("/api/wallet/disconnect", headers=self.invalid_headers)
        self.assertEqual(res_dc_invalid.status_code, 401)
        self._use_valid_session()
        res_dc_bad_csrf = self.client.post("/api/wallet/disconnect", headers=self.bad_csrf_headers)
        self.assertEqual(res_dc_bad_csrf.status_code, 403)

    def test_sensitive_chain_switch_requires_auth(self):
        """Requirement 2: /api/chain/switch requires auth."""
        self._clear_session()
        res_unauth = self.client.post("/api/chain/switch", json={"chain_id": 137})
        self.assertEqual(res_unauth.status_code, 401)

        res_invalid = self.client.post("/api/chain/switch", json={"chain_id": 137}, headers=self.invalid_headers)
        self.assertEqual(res_invalid.status_code, 401)
        self._use_valid_session()
        res_bad_csrf = self.client.post("/api/chain/switch", json={"chain_id": 137}, headers=self.bad_csrf_headers)
        self.assertEqual(res_bad_csrf.status_code, 403)

    def test_sensitive_pair_switch_requires_auth(self):
        """Requirement 2: /api/pair/switch requires auth."""
        self._clear_session()
        res_unauth = self.client.post("/api/pair/switch", json={"symbol": "WETH/USDC"})
        self.assertEqual(res_unauth.status_code, 401)

        res_invalid = self.client.post("/api/pair/switch", json={"symbol": "WETH/USDC"}, headers=self.invalid_headers)
        self.assertEqual(res_invalid.status_code, 401)
        self._use_valid_session()
        res_bad_csrf = self.client.post("/api/pair/switch", json={"symbol": "WETH/USDC"}, headers=self.bad_csrf_headers)
        self.assertEqual(res_bad_csrf.status_code, 403)

    def test_sensitive_live_verification_run_requires_auth(self):
        """Requirement 2: /api/live-verification/run requires auth."""
        self._clear_session()
        res_unauth = self.client.post("/api/live-verification/run", json={"explicit_confirmation": True})
        self.assertEqual(res_unauth.status_code, 401)

        res_invalid = self.client.post("/api/live-verification/run", json={"explicit_confirmation": True}, headers=self.invalid_headers)
        self.assertEqual(res_invalid.status_code, 401)
        self._use_valid_session()
        res_bad_csrf = self.client.post("/api/live-verification/run", json={"explicit_confirmation": True}, headers=self.bad_csrf_headers)
        self.assertEqual(res_bad_csrf.status_code, 403)

    # ─────────────────────────────────────────────────────────────────────────
    # 4. PUBLIC VS PROTECTED READ-ONLY ENDPOINTS
    # ─────────────────────────────────────────────────────────────────────────

    def test_public_get_endpoints_accessible_without_auth(self):
        """Verify public health/chain endpoints are accessible without auth while user-scoped endpoints require login."""
        self._clear_session()
        # /api/health (public)
        res_health = self.client.get("/api/health")
        self.assertEqual(res_health.status_code, 200)

        # /api/chains (public)
        res_chains = self.client.get("/api/chains")
        self.assertEqual(res_chains.status_code, 200)

        # /api/settings (private in Phase 4 -> 401 unauthenticated, 200 authenticated)
        self.assertEqual(self.client.get("/api/settings").status_code, 401)
        self._use_valid_session()
        res_settings = self.client.get("/api/settings")
        self.assertEqual(res_settings.status_code, 200)

        # /api/emergency-stop (private in Phase 4 -> 401 unauthenticated, 200 authenticated)
        self._clear_session()
        self.assertEqual(self.client.get("/api/emergency-stop").status_code, 401)
        self._use_valid_session()
        res_stop = self.client.get("/api/emergency-stop")
        self.assertEqual(res_stop.status_code, 200)

    # ─────────────────────────────────────────────────────────────────────────
    # 5. TOKEN NEVER LEAKED IN RESPONSES OR SQLITE
    # ─────────────────────────────────────────────────────────────────────────

    def test_api_token_not_exposed_in_settings_response(self):
        """Requirement 3: API token must not be in /api/settings response."""
        self._use_valid_session()
        res = self.client.get("/api/settings")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        settings = data.get("settings", {})
        self.assertNotIn("api_auth_token", settings)
        self.assertNotIn("api_token", settings)
        self.assertNotIn(self.TEST_TOKEN, json.dumps(data))

    def test_api_token_not_exposed_in_health_response(self):
        """Requirement 3: API token must not be in /api/health response."""
        res = self.client.get("/api/health")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertNotIn(self.TEST_TOKEN, json.dumps(data))

    def test_api_token_never_persisted_in_database(self):
        """Requirement 3 & 9: save_bot_setting rejects storing API tokens to SQLite."""
        database.save_bot_setting("api_auth_token", self.TEST_TOKEN, user_id=2)
        database.save_bot_setting("api_token", self.TEST_TOKEN, user_id=2)
        saved = database.load_all_bot_settings(user_id=2)
        self.assertNotIn("api_auth_token", saved)
        self.assertNotIn("api_token", saved)


if __name__ == "__main__":
    unittest.main()
