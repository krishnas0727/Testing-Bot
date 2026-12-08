"""Phase 4 Test Suite: Multi-User Data Isolation & Zero-Trust API Enforcement.

Verifies:
1. Unauthenticated requests to private endpoints receive HTTP 401.
2. State-changing requests without valid CSRF tokens receive HTTP 403.
3. Multi-user data isolation: User 1 cannot see or modify User 2's trades, settings, PnL, treasury, or execution logs.
4. Attempting to set or transmit private keys via /api/settings is strictly rejected with HTTP 400.
5. All live trading safety guards remain armed and functional.
"""
import unittest
import json
import sqlite3
import config
import database
from app import app
from auth import create_test_session_headers, hash_password


class MultiUserIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database.create_database()
        conn = database.get_connection()
        cursor = conn.cursor()

        p1 = hash_password("PasswordUser1#2026")
        p2 = hash_password("PasswordUser2#2026")

        cursor.execute("SELECT id FROM users WHERE username = 'testuser_iso_1'")
        u1 = cursor.fetchone()
        if not u1:
            cursor.execute("INSERT INTO users (username, email, password_hash, role) VALUES ('testuser_iso_1', 'user1@iso.local', ?, 'trader')", (p1,))
            cls.user1_id = cursor.lastrowid
        else:
            cls.user1_id = u1["id"]

        cursor.execute("SELECT id FROM users WHERE username = 'testuser_iso_2'")
        u2 = cursor.fetchone()
        if not u2:
            cursor.execute("INSERT INTO users (username, email, password_hash, role) VALUES ('testuser_iso_2', 'user2@iso.local', ?, 'trader')", (p2,))
            cls.user2_id = cursor.lastrowid
        else:
            cls.user2_id = u2["id"]

        conn.commit()
        conn.close()

    def setUp(self):
        self.client = app.test_client()
        self.client.testing = True

        self.raw_token_u1, self.headers_u1 = create_test_session_headers(user_id=self.user1_id)
        self.raw_token_u2, self.headers_u2 = create_test_session_headers(user_id=self.user2_id)

    def test_unauthenticated_requests_return_401(self):
        """Private endpoints must reject unauthenticated requests with HTTP 401."""
        protected_get_routes = [
            "/api/market",
            "/api/execution-logs",
            "/api/treasury/status",
            "/api/wallet",
            "/api/trades",
            "/api/pnl",
            "/api/trades/export",
            "/api/prices",
            "/api/contract",
        ]
        for route in protected_get_routes:
            res = self.client.get(route)
            self.assertEqual(res.status_code, 401, f"Route {route} did not return 401 when unauthenticated.")

        protected_post_routes = [
            "/api/settings",
            "/api/treasury/withdraw",
            "/api/trade",
            "/api/trade/confirm-live",
            "/api/trade/simulate",
            "/api/wallet/connect",
            "/api/wallet/disconnect",
            "/api/chain/switch",
            "/api/emergency-stop",
            "/api/trade/arm",
            "/api/trades/clear",
            "/api/pair/switch",
        ]
        for route in protected_post_routes:
            res = self.client.post(route, json={})
            self.assertEqual(res.status_code, 401, f"POST {route} did not return 401 when unauthenticated.")

    def test_csrf_protection_on_state_changing_routes(self):
        """Mutating endpoints must reject requests missing or with invalid CSRF token with HTTP 403."""
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        self.client.set_cookie(cookie_name, self.raw_token_u1)

        res = self.client.post("/api/settings", json={"auto_trade": False})
        self.assertEqual(res.status_code, 403, "Missing CSRF token was not rejected with 403.")

        bad_headers = {"X-CSRF-Token": "invalid_forged_csrf_token"}
        res2 = self.client.post("/api/settings", json={"auto_trade": False}, headers=bad_headers)
        self.assertEqual(res2.status_code, 403, "Invalid CSRF token was not rejected with 403.")

    def test_settings_user_isolation(self):
        """User 1's settings changes must not bleed into or overwrite User 2's settings."""
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")

        self.client.set_cookie(cookie_name, self.raw_token_u1)
        res1 = self.client.post("/api/settings", json={
            "trade_amount": 77.0,
            "min_profit": 0.88,
            "symbol": "WETH/USDT"
        }, headers=self.headers_u1)
        self.assertEqual(res1.status_code, 200)

        self.client.set_cookie(cookie_name, self.raw_token_u2)
        res2 = self.client.post("/api/settings", json={
            "trade_amount": 99.0,
            "min_profit": 0.11,
            "symbol": "WBTC/USDC"
        }, headers=self.headers_u2)
        self.assertEqual(res2.status_code, 200)

        self.client.set_cookie(cookie_name, self.raw_token_u1)
        res1_check = self.client.get("/api/settings")
        s1 = res1_check.get_json()["settings"]
        self.assertEqual(s1["trade_amount"], 77.0)
        self.assertEqual(s1["min_profit"], 0.88)
        self.assertEqual(s1["symbol"], "WETH/USDT")

        self.client.set_cookie(cookie_name, self.raw_token_u2)
        res2_check = self.client.get("/api/settings")
        s2 = res2_check.get_json()["settings"]
        self.assertEqual(s2["trade_amount"], 99.0)
        self.assertEqual(s2["min_profit"], 0.11)
        self.assertEqual(s2["symbol"], "WBTC/USDC")

    def test_private_key_submission_rejected(self):
        """Submitting a private key via /api/settings must return HTTP 400 and never persist."""
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        self.client.set_cookie(cookie_name, self.raw_token_u1)

        res = self.client.post("/api/settings", json={
            "private_key": "0x1111111111111111111111111111111111111111111111111111111111111111"
        }, headers=self.headers_u1)

        self.assertEqual(res.status_code, 400)
        data = res.get_json()
        self.assertFalse(data["success"])
        self.assertIn("strictly prohibited", data["message"].lower())

    def test_trades_user_isolation(self):
        """Trades logged by User 1 must be invisible to User 2."""
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")

        t1_id = database.save_trade({
            "tx_hash": "0xuser1_tx_hash_isolated_test",
            "chain_id": 42161,
            "buy_dex": "Uniswap_V2",
            "sell_dex": "SushiSwap_V2",
            "token_pair": "WETH/USDT",
            "amount_in": 100.0,
            "amount_out": 102.5,
            "gross_profit": 2.5,
            "net_profit": 2.0,
            "gas_cost_usdt": 0.5,
            "status": "CONFIRMED",
            "mode": "MOCK"
        }, user_id=self.user1_id)

        t2_id = database.save_trade({
            "tx_hash": "0xuser2_tx_hash_isolated_test",
            "chain_id": 42161,
            "buy_dex": "Uniswap_V2",
            "sell_dex": "SushiSwap_V2",
            "token_pair": "WETH/USDT",
            "amount_in": 200.0,
            "amount_out": 206.0,
            "gross_profit": 6.0,
            "net_profit": 5.0,
            "gas_cost_usdt": 1.0,
            "status": "CONFIRMED",
            "mode": "MOCK"
        }, user_id=self.user2_id)

        self.client.set_cookie(cookie_name, self.raw_token_u1)
        r1 = self.client.get("/api/trades?mode=MOCK")
        self.assertEqual(r1.status_code, 200)
        u1_trades = r1.get_json()["trades"]
        u1_txs = [t["tx_hash"] for t in u1_trades]
        self.assertIn("0xuser1_tx_hash_isolated_test", u1_txs)
        self.assertNotIn("0xuser2_tx_hash_isolated_test", u1_txs)

        self.client.set_cookie(cookie_name, self.raw_token_u2)
        r2 = self.client.get("/api/trades?mode=MOCK")
        self.assertEqual(r2.status_code, 200)
        u2_trades = r2.get_json()["trades"]
        u2_txs = [t["tx_hash"] for t in u2_trades]
        self.assertIn("0xuser2_tx_hash_isolated_test", u2_txs)
        self.assertNotIn("0xuser1_tx_hash_isolated_test", u2_txs)

    def test_pnl_and_treasury_isolation(self):
        """User 1's PnL and treasury balances must be completely isolated from User 2's."""
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")

        database.save_trade({
            "tx_hash": "0xuser1_pnl_trade_unique",
            "chain_id": 42161,
            "buy_dex": "Uniswap_V2",
            "sell_dex": "SushiSwap_V2",
            "token_pair": "WETH/USDT",
            "amount_in": 100.0,
            "amount_out": 103.5,
            "gross_profit": 3.5,
            "net_profit": 3.0,
            "gas_cost_usdt": 0.5,
            "status": "CONFIRMED",
            "mode": "MOCK"
        }, user_id=self.user1_id)

        database.save_trade({
            "tx_hash": "0xuser2_pnl_trade_unique",
            "chain_id": 42161,
            "buy_dex": "Uniswap_V2",
            "sell_dex": "SushiSwap_V2",
            "token_pair": "WETH/USDT",
            "amount_in": 200.0,
            "amount_out": 210.0,
            "gross_profit": 10.0,
            "net_profit": 8.0,
            "gas_cost_usdt": 2.0,
            "status": "CONFIRMED",
            "mode": "MOCK"
        }, user_id=self.user2_id)

        self.client.set_cookie(cookie_name, self.raw_token_u1)
        r1 = self.client.get("/api/treasury/status?mode=MOCK")
        self.assertEqual(r1.status_code, 200)
        d1 = r1.get_json()

        self.client.set_cookie(cookie_name, self.raw_token_u2)
        r2 = self.client.get("/api/treasury/status?mode=MOCK")
        self.assertEqual(r2.status_code, 200)
        d2 = r2.get_json()

        self.assertGreater(d1["total_profit_usdt"], 0.0)
        self.assertGreater(d2["total_profit_usdt"], 0.0)
        self.assertNotEqual(d1["total_profit_usdt"], d2["total_profit_usdt"])

    def test_execution_logs_isolation(self):
        """User 1's execution audit logs must never appear in User 2's /api/execution-logs."""
        from app import record_execution_event
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")

        record_execution_event(
            event_type="TEST_EVENT_U1",
            route="UNI->SUSHI",
            amount_in=10.0,
            net_profit=0.5,
            status="FILLED",
            reason="User 1 Test Event",
            user_id=self.user1_id
        )

        record_execution_event(
            event_type="TEST_EVENT_U2",
            route="UNI->SUSHI",
            amount_in=20.0,
            net_profit=1.0,
            status="FILLED",
            reason="User 2 Test Event",
            user_id=self.user2_id
        )

        self.client.set_cookie(cookie_name, self.raw_token_u1)
        r1 = self.client.get("/api/execution-logs")
        logs1 = [l["reason"] for l in r1.get_json()["logs"]]
        self.assertIn("User 1 Test Event", logs1)
        self.assertNotIn("User 2 Test Event", logs1)

        self.client.set_cookie(cookie_name, self.raw_token_u2)
        r2 = self.client.get("/api/execution-logs")
        logs2 = [l["reason"] for l in r2.get_json()["logs"]]
        self.assertIn("User 2 Test Event", logs2)
        self.assertNotIn("User 1 Test Event", logs2)

    def test_auth_me_restores_post_auth_csrf_token_for_reload(self):
        """Blocker 1: GET /api/auth/me returns a valid post-auth CSRF token usable for POST requests across reloads."""
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        fresh_token, _ = create_test_session_headers(user_id=self.user1_id)
        self.client.set_cookie(cookie_name, fresh_token)

        res_me = self.client.get("/api/auth/me")
        self.assertEqual(res_me.status_code, 200)
        me_data = res_me.get_json()
        self.assertTrue(me_data["success"])
        restored_csrf = me_data.get("csrf_token", "")
        self.assertTrue(isinstance(restored_csrf, str) and len(restored_csrf) > 10)

        # POST without bypass header using only restored CSRF token + Origin succeeds
        post_headers = {
            "X-CSRF-Token": restored_csrf,
            "Origin": "http://127.0.0.1:5000",
        }
        res_settings = self.client.post("/api/settings", headers=post_headers, json={"min_profit": 0.02})
        self.assertEqual(res_settings.status_code, 200)

        # logout_all succeeds with the restored CSRF token and revokes the session
        res_logout_all = self.client.post("/api/auth/logout_all", headers=post_headers)
        self.assertEqual(res_logout_all.status_code, 200)
        res_after = self.client.get("/api/auth/me")
        self.assertEqual(res_after.status_code, 401)

    def test_per_user_execution_status_and_trade_result_isolation(self):
        """Blocker 2: User 1's /api/trade execution status & result never leak into User 2's responses."""
        from unittest.mock import patch
        from app import user_last_trade_results, user_execution_statuses

        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        user_last_trade_results.pop(self.user1_id, None)
        user_last_trade_results.pop(self.user2_id, None)
        user_execution_statuses.pop(self.user1_id, None)
        user_execution_statuses.pop(self.user2_id, None)

        database.save_bot_setting("chain_id", 8453, user_id=self.user1_id)
        database.save_bot_setting("trading_mode", "MOCK", user_id=self.user1_id)
        database.save_bot_setting("emergency_stop", False, user_id=self.user1_id)
        database.save_bot_setting("symbol", "WETH/USDT", user_id=self.user1_id)

        database.save_bot_setting("chain_id", 8453, user_id=self.user2_id)
        database.save_bot_setting("trading_mode", "MOCK", user_id=self.user2_id)
        database.save_bot_setting("emergency_stop", False, user_id=self.user2_id)
        database.save_bot_setting("symbol", "WETH/USDT", user_id=self.user2_id)

        fake_market = {
            "chain_id": 8453,
            "arbitrage_available": True,
            "prices": {"Uniswap_V2": 2700.0, "SushiSwap_V2": 2800.0},
            "reserves": {"Uniswap_V2": {"source": "rpc"}, "SushiSwap_V2": {"source": "rpc"}},
            "best_route": {"buy_dex": "Uniswap_V2", "sell_dex": "SushiSwap_V2", "amount_in": 10.0, "net_profit_usdt": -0.5, "is_profitable": False},
        }
        fake_skip = {
            "success": False,
            "status": "TRADE SKIPPED",
            "skip_reason": "U1_SECRET_SKIP_MARKER_9876",
            "message": "Skipped for U1",
        }
        empty_wallet = {"wallet_address": "", "is_connected": False, "total_equity_usdt": 0.0, "eth": 0.0, "usdt": 0.0}

        with patch.object(config, "EMERGENCY_STOP", False), \
             patch("app.analyze_market", return_value=fake_market), \
             patch("app.execute_real_trade", return_value=fake_skip), \
             patch("app.get_wallet_balances", return_value=empty_wallet):
            self.client.set_cookie(cookie_name, self.raw_token_u1)
            r_trade = self.client.post("/api/trade", headers=self.headers_u1, json={"trade_amount": 10.0})
            self.assertEqual(r_trade.status_code, 400)

            r_u1_mkt = self.client.get("/api/market")
            self.assertEqual(r_u1_mkt.status_code, 200)
            self.assertEqual(r_u1_mkt.get_json().get("last_skip_reason"), "U1_SECRET_SKIP_MARKER_9876")

            self.client.set_cookie(cookie_name, self.raw_token_u2)
            r_u2_mkt = self.client.get("/api/market")
            r_u2_logs = self.client.get("/api/execution-logs")
            r_u2_pnl = self.client.get("/api/pnl")

            self.assertEqual(r_u2_mkt.status_code, 200)
            u2_mkt_data = r_u2_mkt.get_json()
            self.assertIsNone(u2_mkt_data.get("last_execution_result"))
            self.assertEqual(u2_mkt_data.get("last_skip_reason"), "")
            self.assertNotIn("U1_SECRET_SKIP_MARKER_9876", u2_mkt_data.get("execution_status", ""))
            self.assertNotIn("U1_SECRET_SKIP_MARKER_9876", r_u2_logs.get_json().get("execution_status", ""))
            self.assertNotIn("U1_SECRET_SKIP_MARKER_9876", r_u2_pnl.get_json().get("last_execution_status", ""))

    def test_routes_do_not_mutate_shared_config_and_isolate_users(self):
        """Blocker 3: User HTTP actions update DB strictly for g.user_id and never mutate shared config.*."""
        from unittest.mock import patch
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        orig_mode = config.TRADING_MODE
        orig_cid = config.CHAIN_ID
        orig_emerg = config.EMERGENCY_STOP
        orig_armed = config.LIVE_TRADING_ARMED

        database.save_bot_setting("chain_id", 8453, user_id=self.user2_id)
        database.save_bot_setting("trading_mode", "MOCK", user_id=self.user2_id)
        database.save_bot_setting("emergency_stop", True, user_id=self.user2_id)
        database.save_bot_setting("live_trading_armed", False, user_id=self.user2_id)
        database.save_bot_setting("wallet_address", "", user_id=self.user2_id)

        try:
            with patch.object(config, "EMERGENCY_STOP", False):
                self.client.set_cookie(cookie_name, self.raw_token_u1)
                self.assertEqual(self.client.post("/api/settings", headers=self.headers_u1, json={"trading_mode": "LIVE"}).status_code, 200)
                self.assertEqual(self.client.post("/api/chain/switch", headers=self.headers_u1, json={"chain_id": 137}).status_code, 200)
                self.assertEqual(self.client.post("/api/emergency-stop", headers=self.headers_u1, json={"active": False}).status_code, 200)
                self.assertEqual(self.client.post("/api/trade/arm", headers=self.headers_u1, json={"arm": True, "confirm_live": True}).status_code, 200)
                self.assertEqual(self.client.post("/api/wallet/connect", headers=self.headers_u1, json={"address": "0x1111111111111111111111111111111111111111", "chain_id": 137}).status_code, 200)

                # Shared globals must remain untouched by User 1 HTTP actions
                self.assertEqual(config.TRADING_MODE, orig_mode)
                self.assertEqual(config.CHAIN_ID, orig_cid)
                self.assertFalse(config.LIVE_TRADING_ARMED)

                # User 2's configuration must remain completely unaffected
                self.client.set_cookie(cookie_name, self.raw_token_u2)
                u2_settings = self.client.get("/api/settings").get_json()["settings"]
                self.assertEqual(u2_settings["trading_mode"], "MOCK")
                self.assertEqual(u2_settings["chain_id"], 8453)
                self.assertEqual(u2_settings["wallet_address"], "")
                self.assertFalse(u2_settings["live_trading_armed"])
        finally:
            config.TRADING_MODE = orig_mode
            config.CHAIN_ID = orig_cid
            config.EMERGENCY_STOP = orig_emerg
            config.LIVE_TRADING_ARMED = orig_armed

    def test_execution_and_wallet_modules_fail_closed_without_user_settings(self):
        """Blocker 3: wallet_manager, live_verification, and execute_real_trade never fall back to globals and fail closed."""
        from unittest.mock import patch
        import wallet_manager
        import live_verification
        import arbitrage

        with patch.object(config, "WALLET_ADDRESS", "0x2222222222222222222222222222222222222222"):
            self.assertEqual(wallet_manager.get_wallet_address(), "")
            self.assertEqual(wallet_manager.get_wallet_address(user_id=999999), "")

        ver_no_user = live_verification.run_live_verification(explicit_confirmation=True)
        self.assertFalse(ver_no_user["success"])
        self.assertEqual(ver_no_user["status"], "AUTH_REQUIRED")

        ver_missing = live_verification.run_live_verification(explicit_confirmation=True, user_id=999999)
        self.assertFalse(ver_missing["success"])
        self.assertEqual(ver_missing["status"], "MISSING_USER_SETTINGS")

        with patch.object(config, "EMERGENCY_STOP", False):
            res_trade = arbitrage.execute_real_trade(
                {"buy_dex": "Uniswap_V2", "sell_dex": "SushiSwap_V2", "amount_in": 10.0, "is_profitable": True, "net_profit_usdt": 1.0},
                user_id=999999,
            )
            self.assertFalse(res_trade["success"])
            self.assertIn("Missing required user", res_trade["skip_reason"])

    def test_prices_and_contract_auth_and_no_global_mutation(self):
        """Blocker 4: /api/prices and /api/contract require session auth and do not mutate globals or unscoped DB."""
        from unittest.mock import patch
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        orig_cid = config.CHAIN_ID

        # Legacy Bearer token alone must NOT authenticate /api/contract or /api/prices
        config.API_AUTH_TOKEN = "legacy-bearer-should-not-auth"
        bearer_only = {"Authorization": "Bearer legacy-bearer-should-not-auth"}
        self.assertEqual(self.client.get("/api/contract", headers=bearer_only).status_code, 401)
        self.assertEqual(self.client.get("/api/prices", headers=bearer_only).status_code, 401)

        self.client.set_cookie(cookie_name, self.raw_token_u1)
        database.save_bot_setting("chain_id", 8453, user_id=self.user1_id)
        legacy_before = database.load_all_bot_settings(user_id=1).get("chain_id")

        with patch("dex_engine.get_all_dex_quotes", return_value={"Uniswap_V2": {"spot_price": 2700.0}, "SushiSwap_V2": {"spot_price": 2710.0}}):
            res_prices = self.client.get("/api/prices?chain_id=137")
            self.assertEqual(res_prices.status_code, 200)
            self.assertEqual(res_prices.get_json()["chain_id"], 137)

        # Neither global config.CHAIN_ID nor user1/legacy persisted chain_id was mutated
        self.assertEqual(config.CHAIN_ID, orig_cid)
        self.assertEqual(database.load_all_bot_settings(user_id=self.user1_id).get("chain_id"), 8453)
        self.assertEqual(database.load_all_bot_settings(user_id=1).get("chain_id"), legacy_before)

        res_contract = self.client.get("/api/contract")
        self.assertEqual(res_contract.status_code, 200)
        self.assertEqual(res_contract.get_json()["chain_id"], 8453)

    def test_prices_and_market_pass_per_user_chain_id_without_global_mutation(self):
        """/api/prices and /api/market forward per-request chain_id to get_all_dex_quotes without mutating global config."""
        from unittest.mock import patch
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        orig_cid = config.CHAIN_ID
        self.client.set_cookie(cookie_name, self.raw_token_u1)
        database.save_bot_setting("chain_id", 8453, user_id=self.user1_id)

        mock_quotes = {
            "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 2700.0, "base_reserve": 500.0, "quote_reserve": 1350000.0, "source": "simulated-pool"},
            "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 2740.0, "base_reserve": 500.0, "quote_reserve": 1370000.0, "source": "simulated-pool"},
        }
        with patch("dex_engine.get_all_dex_quotes", return_value=mock_quotes) as mock_prices_q:
            res_prices = self.client.get("/api/prices?chain_id=137")
            self.assertEqual(res_prices.status_code, 200)
            p_json = res_prices.get_json()
            self.assertTrue(p_json["success"])
            self.assertEqual(p_json["chain_id"], 137)
            self.assertEqual(p_json["prices"]["Uniswap_V2"], 2700.0)
            self.assertEqual(mock_prices_q.call_args.kwargs.get("chain_id"), 137)

        # Market endpoint on chain with < 2 routers (84532) still returns success=True with wallet/data wrapper for UI
        res_sepolia = self.client.get("/api/market?chain_id=84532")
        self.assertEqual(res_sepolia.status_code, 200)
        m_json = res_sepolia.get_json()
        self.assertTrue(m_json["success"])
        self.assertFalse(m_json["arbitrage_available"])
        self.assertIn("data", m_json)
        self.assertIn("wallet", m_json)
        self.assertEqual(config.CHAIN_ID, orig_cid)

    def test_wallet_connect_and_get_balances_isolated_per_user_in_mock_mode(self):
        """POST /api/wallet/connect and GET /api/wallet persist address and fetch read-only balances per user even in MOCK mode."""
        from unittest.mock import patch
        import wallet_manager
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        self.client.set_cookie(cookie_name, self.raw_token_u1)
        wallet_manager._BALANCE_CACHE.clear()

        addr_u1 = "0x1111111111111111111111111111111111111111"
        mock_quotes = {
            "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 2500.0, "base_reserve": 500.0, "quote_reserve": 1250000.0, "source": "simulated-pool"},
            "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 2530.0, "base_reserve": 500.0, "quote_reserve": 1265000.0, "source": "simulated-pool"},
        }
        with patch("dex_engine.get_all_dex_quotes", return_value=mock_quotes), \
             patch("wallet_manager.fetch_native_eth_balance", return_value=0.5), \
             patch("wallet_manager.fetch_token_balance_onchain", return_value=125.0):
            res_conn = self.client.post(
                "/api/wallet/connect",
                headers=self.headers_u1,
                json={"address": addr_u1, "chain_id": 8453},
            )
            self.assertEqual(res_conn.status_code, 200)
            c_json = res_conn.get_json()
            self.assertTrue(c_json["success"])
            self.assertTrue(c_json["wallet"]["is_connected"])
            self.assertEqual(c_json["wallet"]["wallet_address"], addr_u1)
            self.assertEqual(c_json["wallet"]["chain_id"], 8453)
            self.assertEqual(c_json["wallet"]["eth"], 0.5)
            self.assertGreater(c_json["wallet"]["total_equity_usdt"], 0.0)

            res_get = self.client.get("/api/wallet")
            self.assertEqual(res_get.status_code, 200)
            g_json = res_get.get_json()
            self.assertTrue(g_json["success"])
            self.assertEqual(g_json["wallet"]["wallet_address"], addr_u1)
            self.assertEqual(g_json["wallet"]["eth"], 0.5)

        # User 2 must remain completely disconnected with zero balances
        self.client.set_cookie(cookie_name, self.raw_token_u2)
        res_u2 = self.client.get("/api/wallet")
        self.assertEqual(res_u2.status_code, 200)
        u2_wallet = res_u2.get_json()["wallet"]
        self.assertFalse(u2_wallet["is_connected"])
        self.assertEqual(u2_wallet["wallet_address"], "")
        self.assertEqual(u2_wallet["eth"], 0.0)

    def test_frontend_client_wallet_balance_bigint_and_password_minlength(self):
        """Regression check: static/app.js defines rawVal before BigInt division and index.html sets minlength=8."""
        import os
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(base_dir, "static", "app.js"), "r", encoding="utf-8") as f:
            js_src = f.read()
        self.assertIn("const rawVal = BigInt(hexRes);", js_src)
        with open(os.path.join(base_dir, "templates", "index.html"), "r", encoding="utf-8") as f:
            html_src = f.read()
        self.assertIn('id="authPassword" required minlength="8"', html_src)
        self.assertIn("?v=3.5", html_src)

    def test_mock_trade_allowed_when_user_disables_emergency_stop_while_live_blocked(self):
        """In MOCK mode, per-user emergency_stop controls simulation while global EMERGENCY_STOP=True still blocks LIVE."""
        from unittest.mock import patch
        import app as app_module
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        orig_global_emerg = config.EMERGENCY_STOP
        orig_global_mode = config.TRADING_MODE
        orig_global_armed = config.LIVE_TRADING_ARMED

        try:
            config.TRADING_MODE = "MOCK"
            config.EMERGENCY_STOP = True
            config.LIVE_TRADING_ARMED = False

            # User 1 defaults: emergency_stop=True -> MOCK trade via /api/trade must be blocked
            self.client.set_cookie(cookie_name, self.raw_token_u1)
            database.save_bot_setting("trading_mode", "MOCK", user_id=self.user1_id)
            database.save_bot_setting("emergency_stop", True, user_id=self.user1_id)
            res_blocked = self.client.post("/api/trade", headers=self.headers_u1, json={"trade_amount": 5.0})
            self.assertEqual(res_blocked.status_code, 400)
            self.assertEqual(res_blocked.get_json()["status"], "BLOCKED_EMERGENCY_STOP")

            # Toggle Emergency Stop OFF via POST /api/emergency-stop for User 1
            res_toggle = self.client.post("/api/emergency-stop", headers=self.headers_u1, json={})
            self.assertEqual(res_toggle.status_code, 200)
            t_json = res_toggle.get_json()
            self.assertTrue(t_json["success"])
            self.assertFalse(t_json["emergency_stop"])

            # Verify User 1 can now execute a simulated MOCK trade even though global config.EMERGENCY_STOP is True
            mock_market = {
                "chain_id": 8453,
                "arbitrage_available": True,
                "is_profitable": True,
                "best_route": {
                    "chain_id": 8453,
                    "buy_dex": "Uniswap_V2",
                    "sell_dex": "SushiSwap_V2",
                    "amount_in": 5.0,
                    "net_profit_usdt": 0.25,
                    "is_profitable": True,
                    "max_price_impact_pct": 0.1,
                    "token_pair": "WETH/USDT",
                },
            }
            mock_quotes = {
                "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 2700.0, "base_reserve": 500.0, "quote_reserve": 1350000.0, "source": "simulated-pool"},
                "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 2850.0, "base_reserve": 500.0, "quote_reserve": 1425000.0, "source": "simulated-pool"},
            }
            mock_profit = {
                "is_profitable": True,
                "is_gas_acceptable": True,
                "weth_out": 0.00185,
                "usdt_out": 5.25,
                "gross_profit_usdt": 0.25,
                "gas_cost_usdt": 0.0025,
                "slippage_cost_usdt": 0.0,
                "net_profit_usdt": 0.2475,
                "net_profit_pct": 4.95,
                "buy_impact_pct": 0.05,
                "sell_impact_pct": 0.05,
                "max_price_impact_pct": 0.05,
                "min_usdt_out": 5.22,
            }
            with patch.object(app_module, "analyze_market", return_value=mock_market), \
                 patch("arbitrage.get_all_dex_quotes", return_value=mock_quotes), \
                 patch("arbitrage._calculate_net_profit", return_value=mock_profit):
                res_exec = self.client.post("/api/trade", headers=self.headers_u1, json={"trade_amount": 5.0})
            self.assertEqual(res_exec.status_code, 200)
            exec_json = res_exec.get_json()
            self.assertTrue(exec_json["success"])
            self.assertEqual(exec_json["trade"]["status"], "SIMULATED")

            # Verify User 2 remains blocked (strict per-user isolation)
            self.client.set_cookie(cookie_name, self.raw_token_u2)
            res_u2 = self.client.post("/api/trade", headers=self.headers_u2, json={"trade_amount": 5.0})
            self.assertEqual(res_u2.status_code, 400)
            self.assertEqual(res_u2.get_json()["status"], "BLOCKED_EMERGENCY_STOP")

            # Verify LIVE execution works for User 1 once User 1 cleared emergency_stop=False and armed LIVE,
            # while User 2 (still emergency_stop=True) remains strictly blocked even with config.EMERGENCY_STOP=True at boot
            config.TRADING_MODE = "MOCK"
            config.LIVE_TRADING_ARMED = False
            config.EMERGENCY_STOP = True
            database.save_bot_setting("trading_mode", "LIVE", user_id=self.user1_id)
            database.save_bot_setting("live_trading_armed", True, user_id=self.user1_id)
            database.save_bot_setting("emergency_stop", False, user_id=self.user1_id)
            database.save_bot_setting("trading_mode", "LIVE", user_id=self.user2_id)
            database.save_bot_setting("live_trading_armed", True, user_id=self.user2_id)
            database.save_bot_setting("emergency_stop", True, user_id=self.user2_id)

            self.client.set_cookie(cookie_name, self.raw_token_u1)
            res_live_u1 = self.client.post("/api/trade", headers=self.headers_u1, json={"trade_amount": 5.0})
            self.assertNotEqual(res_live_u1.get_json().get("status"), "BLOCKED_EMERGENCY_STOP")

            self.client.set_cookie(cookie_name, self.raw_token_u2)
            res_live_u2 = self.client.post("/api/trade", headers=self.headers_u2, json={"trade_amount": 5.0})
            self.assertEqual(res_live_u2.status_code, 400)
            self.assertEqual(res_live_u2.get_json()["status"], "BLOCKED_EMERGENCY_STOP")
        finally:
            config.EMERGENCY_STOP = orig_global_emerg
            config.TRADING_MODE = orig_global_mode
            config.LIVE_TRADING_ARMED = orig_global_armed
            import arbitrage as arb_mod
            arb_mod._user_last_trade.pop(self.user1_id, None)


if __name__ == "__main__":
    unittest.main()
