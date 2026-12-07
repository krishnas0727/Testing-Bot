"""Phase 5 Step 5.2 Tests: Per-User Background Auto-Trader (MOCK Only) & Risk Circuit Breakers."""

import os
import random
import time
import unittest
from unittest.mock import patch

import config
import database
import arbitrage
import app as app_module
from auth import create_test_session_headers, hash_password


class Phase5AutoTraderAndRiskTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database.create_database()
        conn = database.get_connection()
        cursor = conn.cursor()

        cls.user_ids = {}
        specs = [
            ("p5_user_a", "p5_a@test.local", 1),
            ("p5_user_b", "p5_b@test.local", 1),
            ("p5_user_c", "p5_c@test.local", 1),
            ("p5_user_inactive", "p5_inactive@test.local", 0),
        ]
        pw_hash = hash_password("Phase5StrongPass!2026")
        for uname, email, active in specs:
            cursor.execute("SELECT id FROM users WHERE username = ?", (uname,))
            row = cursor.fetchone()
            if row:
                uid = int(row["id"])
                cursor.execute("UPDATE users SET is_active = ? WHERE id = ?", (active, uid))
            else:
                cursor.execute(
                    "INSERT INTO users (username, email, password_hash, role, is_active) VALUES (?, ?, ?, 'USER', ?)",
                    (uname, email, pw_hash, active),
                )
                uid = int(cursor.lastrowid)
            cls.user_ids[uname] = uid
        conn.commit()
        conn.close()

        cls.uid_a = cls.user_ids["p5_user_a"]
        cls.uid_b = cls.user_ids["p5_user_b"]
        cls.uid_c = cls.user_ids["p5_user_c"]
        cls.uid_inactive = cls.user_ids["p5_user_inactive"]

    def setUp(self):
        self.client = app_module.app.test_client()
        self.client.testing = True

        self._orig_auto = config.AUTO_TRADE_ENABLED
        self._orig_emerg = config.EMERGENCY_STOP
        self._orig_mode = config.TRADING_MODE
        self._orig_armed = config.LIVE_TRADING_ARMED
        self._orig_max_trade = config.MAX_TRADE_AMOUNT
        self._orig_max_loss = config.MAX_DAILY_LOSS_USDT

        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False

        arbitrage._user_last_trade.clear()
        for uid in self.user_ids.values():
            app_module.user_last_trade_results.pop(uid, None)
            app_module.user_execution_statuses.pop(uid, None)
            app_module.user_execution_audit_logs.pop(uid, None)
            database.save_bot_setting("auto_trade", False, user_id=uid)
            database.save_bot_setting("emergency_stop", True, user_id=uid)
            database.save_bot_setting("trading_mode", "MOCK", user_id=uid)
            database.save_bot_setting("live_trading_armed", False, user_id=uid)
            database.save_bot_setting("chain_id", 8453, user_id=uid)
            database.save_bot_setting("symbol", "WETH/USDT", user_id=uid)
            database.save_bot_setting("trade_amount", 5.0, user_id=uid)
            database.save_bot_setting("max_trade_amount", 20.0, user_id=uid)
            database.save_bot_setting("max_daily_loss", 10.0, user_id=uid)
            self._clear_user_test_trades(uid)

    def tearDown(self):
        config.AUTO_TRADE_ENABLED = self._orig_auto
        config.EMERGENCY_STOP = self._orig_emerg
        config.TRADING_MODE = self._orig_mode
        config.LIVE_TRADING_ARMED = self._orig_armed
        config.MAX_TRADE_AMOUNT = self._orig_max_trade
        config.MAX_DAILY_LOSS_USDT = self._orig_max_loss

        for uid in self.user_ids.values():
            database.save_bot_setting("auto_trade", False, user_id=uid)
            database.save_bot_setting("emergency_stop", True, user_id=uid)
            self._clear_user_test_trades(uid)

    def _clear_user_test_trades(self, uid: int):
        conn = database.get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM risk_ledger WHERE user_id = ?", (uid,))
            cursor.execute("DELETE FROM trades WHERE user_id = ?", (uid,))
            conn.commit()
        finally:
            conn.close()

    def test_get_auto_trade_enabled_users_filters_explicitly_opted_in_active_users(self):
        database.save_bot_setting("auto_trade", True, user_id=self.uid_a)
        database.save_bot_setting("auto_trade", False, user_id=self.uid_b)
        database.save_bot_setting("auto_trade", "true", user_id=self.uid_c)
        database.save_bot_setting("auto_trade", True, user_id=self.uid_inactive)

        enabled = database.get_auto_trade_enabled_users()
        self.assertIn(self.uid_a, enabled)
        self.assertNotIn(self.uid_b, enabled)
        self.assertIn(self.uid_c, enabled)
        self.assertNotIn(self.uid_inactive, enabled)

    def test_auto_trader_cycle_fails_closed_under_global_safety_floors(self):
        database.save_bot_setting("auto_trade", True, user_id=self.uid_a)
        database.save_bot_setting("emergency_stop", False, user_id=self.uid_a)
        database.save_bot_setting("trading_mode", "LIVE", user_id=self.uid_a)
        database.save_bot_setting("live_trading_armed", True, user_id=self.uid_a)
        database.save_bot_setting("chain_id", 8453, user_id=self.uid_a)
        database.save_bot_setting("symbol", "WETH/USDT", user_id=self.uid_a)

        # 1. Explicit global killswitch halts entire auto-trade cycle
        config.GLOBAL_AUTO_TRADE_KILLSWITCH = True
        try:
            r1 = app_module.run_auto_trader_cycle()
            self.assertFalse(r1["ran"])
            self.assertEqual(r1["reason"], "GLOBAL_KILLSWITCH")
        finally:
            config.GLOBAL_AUTO_TRADE_KILLSWITCH = False

        # 2. Per-user emergency_stop = True strictly blocks LIVE auto-trading (default state before user unlocks)
        database.save_bot_setting("emergency_stop", True, user_id=self.uid_a)
        config.EMERGENCY_STOP = True
        with patch("app.get_auto_trade_enabled_users", return_value=[self.uid_a]):
            r2 = app_module.run_auto_trader_cycle()
            self.assertTrue(r2["ran"])
            self.assertEqual(r2["executed"], [])
            self.assertIn((self.uid_a, "EMERGENCY_STOP"), r2["skipped"])

    def test_auto_trader_cycle_executes_mock_strictly_for_opted_in_isolated_user(self):
        config.AUTO_TRADE_ENABLED = True
        config.EMERGENCY_STOP = False
        config.TRADING_MODE = "MOCK"

        # User A: opted in, MOCK, emergency_stop=False -> should execute
        database.save_bot_setting("auto_trade", True, user_id=self.uid_a)
        database.save_bot_setting("emergency_stop", False, user_id=self.uid_a)
        database.save_bot_setting("trading_mode", "MOCK", user_id=self.uid_a)

        # User B: opted in, but user emergency_stop=True -> blocked without stopping User A
        database.save_bot_setting("auto_trade", True, user_id=self.uid_b)
        database.save_bot_setting("emergency_stop", True, user_id=self.uid_b)
        database.save_bot_setting("trading_mode", "MOCK", user_id=self.uid_b)

        # User C: opted in, but user mode LIVE -> blocked in background loop
        database.save_bot_setting("auto_trade", True, user_id=self.uid_c)
        database.save_bot_setting("emergency_stop", False, user_id=self.uid_c)
        database.save_bot_setting("trading_mode", "LIVE", user_id=self.uid_c)

        fake_market = {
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

        with patch("app.get_auto_trade_enabled_users", return_value=[self.uid_a, self.uid_b, self.uid_c]), \
             patch("app.analyze_market", return_value=fake_market), \
             patch("arbitrage.get_all_dex_quotes", return_value=mock_quotes), \
             patch("arbitrage._calculate_net_profit", return_value=mock_profit):
            summary = app_module.run_auto_trader_cycle()

        self.assertTrue(summary["ran"])
        self.assertIn(self.uid_a, summary["executed"])
        self.assertNotIn(self.uid_b, summary["executed"])
        self.assertNotIn(self.uid_c, summary["executed"])

        # User A recorded a simulated MOCK trade, User B & C recorded zero trades
        self.assertEqual(len(database.get_all_trades(user_id=self.uid_a)), 1)
        self.assertEqual(database.get_all_trades(user_id=self.uid_a)[0]["status"], "SIMULATED")
        self.assertEqual(len(database.get_all_trades(user_id=self.uid_b)), 0)
        self.assertEqual(len(database.get_all_trades(user_id=self.uid_c)), 0)

        # User A's execution status & result stay strictly isolated
        self.assertEqual(app_module.get_user_execution_status(self.uid_a), "ATOMIC TRADE FILLED")
        self.assertIsNotNone(app_module.get_user_last_trade_result(self.uid_a))
        self.assertEqual(app_module.get_user_execution_status(self.uid_b), "BLOCKED - EMERGENCY STOP ACTIVE")
        self.assertIsNone(app_module.get_user_last_trade_result(self.uid_b))
        self.assertEqual(app_module.get_user_execution_status(self.uid_c), "STANDBY - LIVE TRADING NOT ARMED")

    def test_auto_trader_cycle_exception_on_one_user_does_not_halt_other_users(self):
        config.AUTO_TRADE_ENABLED = True
        config.EMERGENCY_STOP = False
        config.TRADING_MODE = "MOCK"

        for uid in (self.uid_a, self.uid_b):
            database.save_bot_setting("auto_trade", True, user_id=uid)
            database.save_bot_setting("emergency_stop", False, user_id=uid)
            database.save_bot_setting("trading_mode", "MOCK", user_id=uid)

        def flaky_analyze(*args, **kwargs):
            if kwargs.get("user_id") == self.uid_a:
                raise RuntimeError("Simulated per-user error")
            return {"chain_id": 8453, "arbitrage_available": True, "is_profitable": False}

        with patch("app.get_auto_trade_enabled_users", return_value=[self.uid_a, self.uid_b]), \
             patch("app.analyze_market", side_effect=flaky_analyze):
            summary = app_module.run_auto_trader_cycle()

        self.assertIn((self.uid_a, "ERROR"), summary["skipped"])
        self.assertIn((self.uid_b, "NO_PROFITABLE_OPPORTUNITY"), summary["skipped"])

    def test_daily_loss_limit_fails_closed_and_isolates_per_user_and_mode(self):
        # Missing/invalid user_id fails closed
        self.assertTrue(arbitrage.daily_loss_limit_reached(None))
        self.assertTrue(arbitrage.daily_loss_limit_reached(0))
        self.assertTrue(arbitrage.daily_loss_limit_reached(-5))

        # Per-user MOCK daily loss limit trips User A without affecting User B or LIVE ledger
        database.save_bot_setting("max_daily_loss", 2.0, user_id=self.uid_a)
        database.save_bot_setting("max_daily_loss", 5.0, user_id=self.uid_b)

        database.save_trade({
            "tx_hash": "",
            "chain_id": 8453,
            "buy_dex": "Uniswap_V2",
            "sell_dex": "SushiSwap_V2",
            "token_pair": "WETH/USDT",
            "amount_in": 5.0,
            "amount_out": 2.5,
            "gross_profit": -2.5,
            "net_profit": -2.5,
            "status": "FAILED",
            "mode": "MOCK",
        }, user_id=self.uid_a)

        self.assertTrue(arbitrage.daily_loss_limit_reached(user_id=self.uid_a, mode="MOCK"))
        self.assertFalse(arbitrage.daily_loss_limit_reached(user_id=self.uid_b, mode="MOCK"))
        # MOCK loss never trips LIVE risk_ledger breaker
        self.assertFalse(arbitrage.daily_loss_limit_reached(user_id=self.uid_a, mode="LIVE"))

    def test_trade_size_bounds_enforced_per_user_in_mock_and_live(self):
        config.EMERGENCY_STOP = False
        config.TRADING_MODE = "MOCK"
        database.save_bot_setting("emergency_stop", False, user_id=self.uid_a)
        database.save_bot_setting("trading_mode", "MOCK", user_id=self.uid_a)
        database.save_bot_setting("max_trade_amount", 4.0, user_id=self.uid_a)

        route = {
            "chain_id": 8453,
            "buy_dex": "Uniswap_V2",
            "sell_dex": "SushiSwap_V2",
            "amount_in": 10.0,
            "net_profit_usdt": 0.5,
            "is_profitable": True,
            "token_pair": "WETH/USDT",
        }
        res_over = arbitrage.execute_real_trade(route, custom_amount=10.0, is_manual=True, user_id=self.uid_a)
        self.assertFalse(res_over["success"])
        self.assertIn("TRADE SIZE LIMIT", res_over["skip_reason"])

        res_under = arbitrage.execute_real_trade(route, custom_amount=0.00001, is_manual=True, user_id=self.uid_a)
        self.assertFalse(res_under["success"])
        self.assertIn("TRADE SIZE LIMIT", res_under["skip_reason"])

        # LIVE branch also enforces effective_max_trade and MIN_TRADE_AMOUNT consistently
        config.TRADING_MODE = "LIVE"
        database.save_bot_setting("trading_mode", "LIVE", user_id=self.uid_a)
        database.save_bot_setting("live_trading_armed", True, user_id=self.uid_a)
        database.save_bot_setting("wallet_address", "0x1bcea3bc88cd89f3a5de9c07a5c7b6f2b4f501b4", user_id=self.uid_a)
        fake_wallet = {
            "is_connected": True,
            "wallet_address": "0x1bcea3bc88cd89f3a5de9c07a5c7b6f2b4f501b4",
            "total_stable_usdt": 100.0,
            "eth": 0.1,
        }
        with patch("wallet_manager.get_wallet_balances", return_value=fake_wallet):
            res_live_over = arbitrage.execute_real_trade(route, custom_amount=10.0, is_manual=True, user_id=self.uid_a)
            self.assertFalse(res_live_over["success"])
            self.assertIn("TRADE SIZE LIMIT", res_live_over["skip_reason"])

    def test_analyze_market_accepts_per_user_context(self):
        database.save_bot_setting("chain_id", 137, user_id=self.uid_a)
        database.save_bot_setting("symbol", "WETH/USDC", user_id=self.uid_a)
        database.save_bot_setting("trade_amount", 6.0, user_id=self.uid_a)
        mock_quotes = {
            "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 2700.0, "base_reserve": 500.0, "quote_reserve": 1350000.0, "source": "simulated-pool"},
            "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 2820.0, "base_reserve": 500.0, "quote_reserve": 1410000.0, "source": "simulated-pool"},
        }
        with patch("arbitrage.get_all_dex_quotes", return_value=mock_quotes) as mock_q:
            res = arbitrage.analyze_market(user_id=self.uid_a, chain_id=137, symbol="WETH/USDC", trading_mode="MOCK")
        self.assertIsNotNone(res)
        self.assertEqual(res["chain_id"], 137)
        self.assertEqual(res["trade_amount"], 6.0)
        mock_q.assert_called_once_with(6.0, "WETH", "USDC", chain_id=137)

    def test_settings_api_persists_caps_and_rejects_invalid_risk_limits(self):
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        raw_tok, headers = create_test_session_headers(user_id=self.uid_a)
        self.client.set_cookie(cookie_name, raw_tok)

        # Exceeding global ceiling is capped to config limits
        res = self.client.post(
            "/api/settings",
            headers=headers,
            json={"max_trade_amount": 99999.0, "max_daily_loss": 99999.0},
        )
        self.assertEqual(res.status_code, 200)
        s = res.get_json()["settings"]
        self.assertEqual(s["max_trade_amount"], float(config.MAX_TRADE_AMOUNT))
        self.assertEqual(s["max_daily_loss"], float(config.MAX_DAILY_LOSS_USDT))

        # Tighter per-user values persist cleanly
        res_ok = self.client.post(
            "/api/settings",
            headers=headers,
            json={"max_trade_amount": 7.5, "max_daily_loss": 3.5},
        )
        self.assertEqual(res_ok.status_code, 200)
        self.assertEqual(res_ok.get_json()["settings"]["max_trade_amount"], 7.5)
        self.assertEqual(res_ok.get_json()["settings"]["max_daily_loss"], 3.5)

        # Invalid negative values rejected with 400
        self.assertEqual(
            self.client.post("/api/settings", headers=headers, json={"max_daily_loss": -1}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post("/api/settings", headers=headers, json={"max_trade_amount": 0}).status_code,
            400,
        )

    def test_frontend_includes_logout_all_and_risk_limit_controls(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        html = open(os.path.join(root, "templates", "index.html"), encoding="utf-8").read()
        js = open(os.path.join(root, "static", "app.js"), encoding="utf-8").read()

        self.assertIn("btnHeaderLogoutAll", html)
        self.assertIn("handleUserLogoutAll()", html)
        self.assertIn("cfgMaxTradeAmount", html)
        self.assertIn("cfgMaxDailyLoss", html)
        self.assertIn("cfgMaxTradeAmount", js)
        self.assertIn("cfgMaxDailyLoss", js)

    def test_e2e_multi_user_workflow_with_auto_trader_and_logout_all(self):
        """Step 5.3 E2E: full HTTP register/login, CSRF reload, auto-trade cycle, loss breaker, and logout_all."""
        suffix = f"{int(time.time() * 1000) % 1000000}_{random.randint(100, 999)}"
        uname_a = f"e2e_user_a_{suffix}"
        uname_b = f"e2e_user_b_{suffix}"
        pwd_a = "StrongPassUserA!2026"
        pwd_b = "StrongPassUserB!2026"

        o1, o2 = random.randint(20, 240), random.randint(20, 240)
        client_a = app_module.app.test_client()
        client_a2 = app_module.app.test_client()  # Second device/session for User A
        client_b = app_module.app.test_client()
        for cl, ip in ((client_a, f"10.{o1}.{o2}.11"), (client_a2, f"10.{o1}.{o2}.12"), (client_b, f"10.{o1}.{o2}.22")):
            cl.testing = True
            cl.environ_base["REMOTE_ADDR"] = ip
            cl.environ_base["HTTP_ORIGIN"] = "http://127.0.0.1:5000"

        created_uids = []
        try:
            # 1. Register & log in User A (two devices) and User B using real pre-auth CSRF flow
            def _register_and_login(cl, uname, email, pwd):
                r_csrf = cl.get("/api/auth/csrf")
                self.assertEqual(r_csrf.status_code, 200)
                pre_csrf = r_csrf.get_json()["csrf_token"]
                r_reg = cl.post(
                    "/api/auth/register",
                    headers={"X-CSRF-Token": pre_csrf, "Origin": "http://127.0.0.1:5000"},
                    json={"username": uname, "email": email, "password": pwd},
                )
                self.assertEqual(r_reg.status_code, 201, r_reg.get_data(as_text=True))
                uid = int(r_reg.get_json()["user"]["id"])

                r_csrf2 = cl.get("/api/auth/csrf")
                pre_csrf2 = r_csrf2.get_json()["csrf_token"]
                r_login = cl.post(
                    "/api/auth/login",
                    headers={"X-CSRF-Token": pre_csrf2, "Origin": "http://127.0.0.1:5000"},
                    json={"username": uname, "password": pwd},
                )
                self.assertEqual(r_login.status_code, 200, r_login.get_data(as_text=True))
                return uid

            uid_a = _register_and_login(client_a, uname_a, f"{uname_a}@e2e.local", pwd_a)
            created_uids.append(uid_a)
            uid_b = _register_and_login(client_b, uname_b, f"{uname_b}@e2e.local", pwd_b)
            created_uids.append(uid_b)
            self.assertNotEqual(uid_a, uid_b)

            # Log in User A on second device (client_a2)
            r_c2 = client_a2.get("/api/auth/csrf")
            r_l2 = client_a2.post(
                "/api/auth/login",
                headers={"X-CSRF-Token": r_c2.get_json()["csrf_token"], "Origin": "http://127.0.0.1:5000"},
                json={"username": uname_a, "password": pwd_a},
            )
            self.assertEqual(r_l2.status_code, 200)

            # 2. Simulate page reload: GET /api/auth/me restores session-bound post-auth CSRF token
            me_a = client_a.get("/api/auth/me")
            me_b = client_b.get("/api/auth/me")
            self.assertEqual(me_a.status_code, 200)
            self.assertEqual(me_b.status_code, 200)
            csrf_a = me_a.get_json().get("csrf_token", "")
            csrf_b = me_b.get_json().get("csrf_token", "")
            self.assertTrue(len(csrf_a) > 10 and len(csrf_b) > 10)

            headers_a = {"X-CSRF-Token": csrf_a, "Origin": "http://127.0.0.1:5000"}
            headers_b = {"X-CSRF-Token": csrf_b, "Origin": "http://127.0.0.1:5000"}

            # 3. User A opts into auto_trade in MOCK with risk bounds and disables per-user emergency_stop
            self.assertEqual(client_a.post(
                "/api/settings",
                headers=headers_a,
                json={
                    "auto_trade": True,
                    "trading_mode": "MOCK",
                    "chain_id": 8453,
                    "symbol": "WETH/USDT",
                    "trade_amount": 5.0,
                    "max_trade_amount": 10.0,
                    "max_daily_loss": 2.0,
                },
            ).status_code, 200)
            self.assertEqual(client_a.post("/api/emergency-stop", headers=headers_a, json={"active": False}).status_code, 200)

            # User B keeps auto_trade=false and emergency_stop=true
            self.assertEqual(client_b.post(
                "/api/settings",
                headers=headers_b,
                json={"auto_trade": False, "chain_id": 8453, "symbol": "WETH/USDT"},
            ).status_code, 200)

            # 4. Run one controlled background cycle in MOCK mode (keep patches active while AUTO_TRADE_ENABLED=True)
            fake_market = {
                "chain_id": 8453,
                "chain_name": "base",
                "chain_label": "Base L2 Mainnet",
                "arbitrage_available": True,
                "is_profitable": True,
                "prices": {"Uniswap_V2": 2700.0, "SushiSwap_V2": 2850.0},
                "reserves": {"Uniswap_V2": {"source": "simulated-pool"}, "SushiSwap_V2": {"source": "simulated-pool"}},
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
            empty_wallet = {"wallet_address": "", "is_connected": False, "total_equity_usdt": 0.0, "eth": 0.0, "usdt": 0.0}

            with patch("app.get_auto_trade_enabled_users", return_value=[uid_a]), \
                 patch("app.analyze_market", return_value=fake_market), \
                 patch("arbitrage.get_all_dex_quotes", return_value=mock_quotes), \
                 patch("arbitrage._calculate_net_profit", return_value=mock_profit), \
                 patch("app.get_wallet_balances", return_value=empty_wallet):
                config.AUTO_TRADE_ENABLED = True
                config.EMERGENCY_STOP = False
                config.TRADING_MODE = "MOCK"
                try:
                    cycle1 = app_module.run_auto_trader_cycle()
                    self.assertTrue(cycle1["ran"])
                    self.assertEqual(cycle1["executed"], [uid_a])

                    # Check isolated HTTP views for User A vs User B
                    logs_res_a = client_a.get("/api/execution-logs").get_json()
                    logs_res_b = client_b.get("/api/execution-logs").get_json()
                    self.assertEqual(logs_res_a["execution_status"], "ATOMIC TRADE FILLED")
                    self.assertTrue(any(l["event_type"] == "TRADE_FILLED" for l in logs_res_a["logs"]))
                    self.assertNotEqual(logs_res_b["execution_status"], "ATOMIC TRADE FILLED")
                    self.assertEqual(len(logs_res_b["logs"]), 0)

                    mkt_a = client_a.get("/api/market").get_json()
                    mkt_b = client_b.get("/api/market").get_json()
                    self.assertIsNotNone(mkt_a["last_execution_result"])
                    self.assertTrue(mkt_a["last_execution_result"].get("success"))
                    self.assertTrue(any(l["event_type"] == "TRADE_FILLED" for l in mkt_a["execution_logs"]))
                    self.assertIsNone(mkt_b["last_execution_result"])
                    self.assertEqual(len(mkt_b["execution_logs"]), 0)
                    self.assertEqual(mkt_b["execution_status"], "BLOCKED - EMERGENCY STOP ACTIVE")

                    trades_a = client_a.get("/api/trades?mode=MOCK").get_json()["trades"]
                    trades_b = client_b.get("/api/trades?mode=MOCK").get_json()["trades"]
                    self.assertEqual(len(trades_a), 1)
                    self.assertEqual(trades_a[0]["status"], "SIMULATED")
                    self.assertEqual(len(trades_b), 0)

                    # 5. User A hits max_daily_loss ($2.00) -> next cycle trips circuit breaker and blocks further trades
                    database.save_trade({
                        "tx_hash": "",
                        "chain_id": 8453,
                        "buy_dex": "Uniswap_V2",
                        "sell_dex": "SushiSwap_V2",
                        "token_pair": "WETH/USDT",
                        "amount_in": 5.0,
                        "amount_out": 2.0,
                        "gross_profit": -3.0,
                        "net_profit": -3.0,
                        "status": "FAILED",
                        "mode": "MOCK",
                    }, user_id=uid_a)

                    cycle2 = app_module.run_auto_trader_cycle()
                    self.assertTrue(cycle2["ran"])
                    self.assertEqual(cycle2["executed"], [])
                    self.assertIn((uid_a, "DAILY_LOSS_LIMIT"), cycle2["skipped"])
                    self.assertEqual(
                        client_a.get("/api/execution-logs").get_json()["execution_status"],
                        "BLOCKED - DAILY LOSS LIMIT REACHED",
                    )
                    # Still only 1 SIMULATED trade (+ the FAILED loss row), no second execution
                    self.assertEqual(len(client_a.get("/api/trades?mode=MOCK").get_json()["trades"]), 2)
                    self.assertEqual(len(client_b.get("/api/trades?mode=MOCK").get_json()["trades"]), 0)
                finally:
                    config.AUTO_TRADE_ENABLED = False
                    config.EMERGENCY_STOP = True

            # 6. User A invokes POST /api/auth/logout_all -> all User A sessions revoked; User B stays logged in
            r_logout_all = client_a.post("/api/auth/logout_all", headers=headers_a)
            self.assertEqual(r_logout_all.status_code, 200)
            self.assertEqual(client_a.get("/api/auth/me").status_code, 401)
            self.assertEqual(client_a2.get("/api/auth/me").status_code, 401)
            self.assertEqual(client_b.get("/api/auth/me").status_code, 200)
        finally:
            for uid in created_uids:
                app_module.user_last_trade_results.pop(uid, None)
                app_module.user_execution_statuses.pop(uid, None)
                app_module.user_execution_audit_logs.pop(uid, None)
            if created_uids:
                conn = database.get_connection()
                try:
                    cur = conn.cursor()
                    for uid in created_uids:
                        cur.execute("DELETE FROM user_sessions WHERE user_id = ?", (uid,))
                        cur.execute("DELETE FROM bot_settings WHERE user_id = ?", (uid,))
                        cur.execute("DELETE FROM risk_ledger WHERE user_id = ?", (uid,))
                        cur.execute("DELETE FROM trades WHERE user_id = ?", (uid,))
                        cur.execute("DELETE FROM users WHERE id = ?", (uid,))
                    conn.commit()
                finally:
                    conn.close()


if __name__ == "__main__":
    unittest.main()
