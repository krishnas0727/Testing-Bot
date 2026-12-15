"""Step 5 verification tests:
1. Platform-provided API keys (v3 migration, issuance, authentication, scopes, isolation, revocation).
2. Unified canonical UTC ISO 'Z' timestamps and server_timestamp_ms sync across backend and frontend.
3. Automatic background auto-trading for opted-in MOCK users (even under startup defaults)
   and armed LIVE users (with non-custodial PENDING_SIGNATURE handling and fail-closed safety guards).
"""
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import config
import database
import auth
import arbitrage
import app as app_module
from migrations import run_migration_v1, run_migration_v2, run_migration_v3


ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


class Step5Tests(unittest.TestCase):
    def setUp(self):
        self._orig_db = config.DATABASE_NAME
        self._orig_db_mod = database.DATABASE_NAME
        self._orig_enforce_csrf = getattr(config, "ENFORCE_CSRF", True)
        self._orig_auto_trade = config.AUTO_TRADE_ENABLED
        self._orig_emerg = config.EMERGENCY_STOP
        self._orig_mode = config.TRADING_MODE
        self._orig_armed = config.LIVE_TRADING_ARMED
        self._orig_pk = getattr(config, "PRIVATE_KEY", "")

        self._tmp_dir = tempfile.mkdtemp(prefix="step5_test_")
        self.db_path = os.path.join(self._tmp_dir, "step5.db")
        config.DATABASE_NAME = self.db_path
        database.DATABASE_NAME = self.db_path

        run_migration_v1(self.db_path)
        run_migration_v2(self.db_path)
        run_migration_v3(self.db_path)

        pw_hash = auth.hash_password("SecurePass123!")
        self.uid1 = self._create_user("alice_step5", "alice5@example.com", pw_hash, role="USER")
        self.uid2 = self._create_user("bob_step5", "bob5@example.com", pw_hash, role="USER")
        self.admin_uid = self._create_user("admin_step5", "admin5@example.com", pw_hash, role="ADMIN")

    def _create_user(self, username: str, email: str, pw_hash: str, role: str = "USER") -> int:
        conn = database.get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO users (username, email, password_hash, role, is_active) VALUES (?, ?, ?, ?, 1)",
                (username, email, pw_hash, role),
            )
            uid = int(cur.lastrowid)
            conn.commit()
            return uid
        finally:
            conn.close()

    def tearDown(self):
        config.DATABASE_NAME = self._orig_db
        database.DATABASE_NAME = self._orig_db_mod
        config.ENFORCE_CSRF = self._orig_enforce_csrf
        config.AUTO_TRADE_ENABLED = self._orig_auto_trade
        config.EMERGENCY_STOP = self._orig_emerg
        config.TRADING_MODE = self._orig_mode
        config.LIVE_TRADING_ARMED = self._orig_armed
        config.PRIVATE_KEY = self._orig_pk
        config.GLOBAL_AUTO_TRADE_KILLSWITCH = False
        arbitrage._user_last_trade.clear()
        for uid in (self.uid1, self.uid2, self.admin_uid):
            app_module.user_last_trade_results.pop(uid, None)
            app_module.user_execution_statuses.pop(uid, None)
            app_module.user_execution_audit_logs.pop(uid, None)

    def _login_client(self, uid: int, username: str, role: str = "USER"):
        client = app_module.app.test_client()
        raw_tok, headers = auth.create_test_session_headers(uid, "127.0.0.1", "step5-test")
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        client.set_cookie(cookie_name, raw_tok)
        return client, headers

    # ============================================================
    # 1. PLATFORM-PROVIDED API KEYS
    # ============================================================

    def test_migration_v3_idempotent_and_table_exists(self):
        res = run_migration_v3(self.db_path)
        self.assertEqual(res["status"], "ALREADY_APPLIED")
        conn = sqlite3.connect(self.db_path)
        try:
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='user_api_keys'")
            self.assertIsNotNone(cur.fetchone())
            cur.execute("SELECT MAX(version) FROM schema_migrations")
            self.assertGreaterEqual(cur.fetchone()[0], 3)
        finally:
            conn.close()

    def test_platform_api_key_lifecycle_auth_scopes_isolation_and_revocation(self):
        client1, hdrs1 = self._login_client(self.uid1, "alice_step5")
        client2, hdrs2 = self._login_client(self.uid2, "bob_step5")
        client_admin, hdrs_admin = self._login_client(self.admin_uid, "admin_step5", role="ADMIN")

        # 1. User 1 issues a full read,trade key & a read-only key via session cookie
        r_issue = client1.post(
            "/api/developer/keys",
            json={"label": "Algo Script", "scopes": "read,trade"},
            headers=hdrs1,
        )
        self.assertEqual(r_issue.status_code, 201)
        issued = r_issue.get_json()["key"]
        raw_full_key = issued["api_key"]
        full_key_id = issued["id"]
        self.assertTrue(raw_full_key.startswith("dex_"))
        self.assertEqual(issued["key_prefix"], raw_full_key[:12])

        r_read_issue = client1.post(
            "/api/developer/keys",
            json={"label": "Monitor Only", "scopes": "read"},
            headers=hdrs1,
        )
        self.assertEqual(r_read_issue.status_code, 201)
        raw_read_key = r_read_issue.get_json()["key"]["api_key"]

        # 2. List keys never exposes key_hash or plaintext key
        r_list = client1.get("/api/developer/keys")
        self.assertEqual(r_list.status_code, 200)
        keys = r_list.get_json()["keys"]
        self.assertEqual(len(keys), 2)
        for item in keys:
            self.assertNotIn("key_hash", item)
            self.assertNotIn("api_key", item)

        # 3. Cross-user isolation: User 2 sees 0 keys & cannot revoke User 1's key
        self.assertEqual(len(client2.get("/api/developer/keys").get_json()["keys"]), 0)
        self.assertEqual(client2.delete(f"/api/developer/keys/{full_key_id}", headers=hdrs2).status_code, 404)

        # 4. External HTTP client (no cookies, no CSRF) authenticates cleanly via X-API-Key and Bearer dex_...
        ext = app_module.app.test_client()
        r_ext_settings = ext.get("/api/settings", headers={"X-API-Key": raw_full_key})
        self.assertEqual(r_ext_settings.status_code, 200)

        r_ext_bearer = ext.get("/api/developer/keys", headers={"Authorization": f"Bearer {raw_full_key}"})
        self.assertEqual(r_ext_bearer.status_code, 200)

        # Legacy non-dex_ Bearer token must remain rejected with 401
        r_legacy = ext.get("/api/settings", headers={"Authorization": "Bearer legacy-token-must-fail"})
        self.assertEqual(r_legacy.status_code, 401)

        # 5. API key trade-scoped POST works without CSRF cookies; read-only key is rejected (403)
        r_post_ok = ext.post(
            "/api/auto-trade",
            json={"enabled": True},
            headers={"Authorization": f"Bearer {raw_full_key}"},
        )
        self.assertEqual(r_post_ok.status_code, 200)
        self.assertTrue(database.load_all_bot_settings(user_id=self.uid1)["auto_trade"])
        self.assertFalse(database.load_all_bot_settings(user_id=self.uid2).get("auto_trade", False))

        r_read_only_write = ext.post(
            "/api/trade",
            json={},
            headers={"X-API-Key": raw_read_key},
        )
        self.assertEqual(r_read_only_write.status_code, 403)

        # 6. Admin provisioning works for ADMIN and fails (403) for standard USER
        self.assertEqual(
            client2.post(f"/api/admin/users/{self.uid1}/keys", json={"label": "Forbidden"}, headers=hdrs2).status_code,
            403,
        )
        r_adm = client_admin.post(
            f"/api/admin/users/{self.uid2}/keys",
            json={"label": "Admin Provisioned", "scopes": "read"},
            headers=hdrs_admin,
        )
        self.assertEqual(r_adm.status_code, 201)

        # 7. Revoking key immediately blocks further API key auth (401)
        r_del = client1.delete(f"/api/developer/keys/{full_key_id}", headers=hdrs1)
        self.assertEqual(r_del.status_code, 200)
        r_after_revoke = ext.get("/api/settings", headers={"X-API-Key": raw_full_key})
        self.assertEqual(r_after_revoke.status_code, 401)

    # ============================================================
    # 2. UNIFIED UTC TIME ACROSS BACKEND & FRONTEND
    # ============================================================

    def test_canonical_utc_timestamps_and_frontend_apptime_present(self):
        self.assertRegex(database.utc_now_iso(), ISO_UTC_RE)
        self.assertIsInstance(database.utc_now_ms(), int)

        client1, hdrs1 = self._login_client(self.uid1, "alice_step5")

        r_health = client1.get("/api/health")
        j_health = r_health.get_json()
        self.assertRegex(j_health["server_time_utc"], ISO_UTC_RE)
        self.assertIsInstance(j_health["server_timestamp_ms"], int)

        fake_market = {
            "chain_id": 8453,
            "chain_name": "base",
            "chain_label": "Base Mainnet",
            "arbitrage_available": True,
            "best_route": {"buy_dex": "Uniswap_V2", "sell_dex": "SushiSwap_V2", "net_profit_usdt": 0.1, "amount_in": 5.0},
            "opportunities": [],
            "prices": {"Uniswap_V2": 2000.0, "SushiSwap_V2": 2010.0},
            "reserves": {},
            "is_profitable": True,
            "timestamp": database.utc_now_ms(),
            "timestamp_utc": database.utc_now_iso(),
        }
        with patch("app.analyze_market", return_value=fake_market):
            r_mkt = client1.get("/api/market")
        j_mkt = r_mkt.get_json()
        self.assertRegex(j_mkt["server_time_utc"], ISO_UTC_RE)
        self.assertIsInstance(j_mkt["server_timestamp_ms"], int)

        with patch("dex_engine.get_all_dex_quotes", return_value={"Uniswap_V2": {"spot_price": 2000.0}}):
            r_px = client1.get("/api/prices")
        j_px = r_px.get_json()
        self.assertRegex(j_px["server_time_utc"], ISO_UTC_RE)
        self.assertIsInstance(j_px["server_timestamp_ms"], int)

        r_trades = client1.get("/api/trades")
        j_trades = r_trades.get_json()
        self.assertRegex(j_trades["server_time_utc"], ISO_UTC_RE)
        self.assertIsInstance(j_trades["server_timestamp_ms"], int)

        app_module.record_execution_event("TEST_EVT", "A -> B", 5.0, 0.25, "FILLED", "unit test", user_id=self.uid1)
        logs = client1.get("/api/execution-logs").get_json()["logs"]
        self.assertRegex(logs[0]["timestamp"], ISO_UTC_RE)

        trade_id = database.save_trade({
            "chain_id": 8453,
            "buy_dex": "Uniswap_V2",
            "sell_dex": "SushiSwap_V2",
            "token_pair": "WETH/USDT",
            "amount_in": 5.0,
            "amount_out": 5.2,
            "gross_profit": 0.2,
            "net_profit": 0.18,
            "status": "SIMULATED",
            "mode": "MOCK",
        }, user_id=self.uid1)
        self.assertGreater(trade_id, 0)
        saved = database.get_all_trades(user_id=self.uid1)[0]
        self.assertRegex(saved["created_at"], ISO_UTC_RE)

        js_src = open(os.path.join(BASE_DIR, "static", "app.js"), encoding="utf-8").read()
        self.assertIn("const AppTime =", js_src)
        self.assertIn("AppTime.syncFromPayload", js_src)
        self.assertIn("AppTime.formatDateTime", js_src)

        html_src = open(os.path.join(BASE_DIR, "templates", "index.html"), encoding="utf-8").read()
        self.assertIn("platformApiAccessCard", html_src)
        self.assertIn("?v=4.3", html_src)

    # ============================================================
    # 3. AUTOMATIC BACKGROUND AUTO-TRADING
    # ============================================================

    def test_auto_trader_executes_mock_automatically_even_under_startup_defaults(self):
        # Strictly maintain startup defaults:
        config.TRADING_MODE = "MOCK"
        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True
        config.LIVE_TRADING_ARMED = False

        # User 1: MOCK, auto_trade_enabled=True, emergency_stop=False -> executes automatically!
        database.save_bot_setting("trading_mode", "MOCK", user_id=self.uid1)
        database.save_bot_setting("auto_trade_enabled", True, user_id=self.uid1)
        database.save_bot_setting("emergency_stop", False, user_id=self.uid1)
        database.save_bot_setting("chain_id", 8453, user_id=self.uid1)
        database.save_bot_setting("symbol", "WETH/USDT", user_id=self.uid1)
        database.save_bot_setting("trade_amount", 5.0, user_id=self.uid1)

        # User 2: auto_trade_enabled=True BUT emergency_stop=True -> must remain blocked!
        database.save_bot_setting("trading_mode", "MOCK", user_id=self.uid2)
        database.save_bot_setting("auto_trade_enabled", True, user_id=self.uid2)
        database.save_bot_setting("emergency_stop", True, user_id=self.uid2)
        database.save_bot_setting("chain_id", 8453, user_id=self.uid2)
        database.save_bot_setting("symbol", "WETH/USDT", user_id=self.uid2)

        # Admin: LIVE mode, armed=True, emergency_stop=True initially -> stays blocked until toggled OFF
        database.save_bot_setting("trading_mode", "LIVE", user_id=self.admin_uid)
        database.save_bot_setting("auto_trade", True, user_id=self.admin_uid)
        database.save_bot_setting("live_trading_armed", True, user_id=self.admin_uid)
        database.save_bot_setting("emergency_stop", True, user_id=self.admin_uid)
        database.save_bot_setting("chain_id", 8453, user_id=self.admin_uid)
        database.save_bot_setting("symbol", "WETH/USDT", user_id=self.admin_uid)

        self.assertIn("AUTO-TRADING", app_module.get_engine_status(chain_id=8453, user_id=self.uid1))

        fake_market = {
            "chain_id": 8453,
            "chain_name": "base",
            "chain_label": "Base Mainnet",
            "arbitrage_available": True,
            "is_profitable": True,
            "prices": {"Uniswap_V2": 2000.0, "SushiSwap_V2": 2100.0},
            "reserves": {},
            "best_route": {
                "buy_dex": "Uniswap_V2",
                "sell_dex": "SushiSwap_V2",
                "token_pair": "WETH/USDT",
                "chain_id": 8453,
                "amount_in": 5.0,
                "weth_amount": 0.0025,
                "buy_price": 2000.0,
                "sell_price": 2100.0,
                "gross_return_usdt": 5.25,
                "gross_profit_usdt": 0.25,
                "gas_cost_usdt": 0.01,
                "net_profit_usdt": 0.24,
                "max_price_impact_pct": 0.05,
                "token_pair": "WETH/USDT",
                "timestamp": database.utc_now_ms(),
            },
        }
        mock_quotes = {
            "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 2000.0, "effective_price": 2000.0, "amount_out_human": 0.0025, "price_impact_pct": 0.05, "base_reserve": 5000.0, "quote_reserve": 10000000.0, "source": "simulated-pool"},
            "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 2100.0, "effective_price": 2100.0, "amount_out_human": 5.25, "price_impact_pct": 0.05, "base_reserve": 5000.0, "quote_reserve": 10500000.0, "source": "simulated-pool"},
        }
        mock_profit = {
            "is_profitable": True,
            "is_gas_acceptable": True,
            "weth_out": 0.0025,
            "usdt_out": 5.25,
            "gross_profit_usdt": 0.25,
            "gas_cost_usdt": 0.01,
            "slippage_cost_usdt": 0.01,
            "net_profit_usdt": 0.23,
            "net_profit_pct": 4.6,
            "buy_impact_pct": 0.05,
            "sell_impact_pct": 0.05,
            "max_price_impact_pct": 0.05,
            "min_usdt_out": 5.22,
        }

        with patch("app.analyze_market", return_value=fake_market), \
             patch("arbitrage.get_all_dex_quotes", return_value=mock_quotes), \
             patch("arbitrage._calculate_net_profit", return_value=mock_profit):
            res = app_module.run_auto_trader_cycle()

        self.assertTrue(res["ran"])
        self.assertEqual(res["executed"], [self.uid1])
        self.assertIn((self.uid2, "EMERGENCY_STOP"), res["skipped"])
        self.assertIn((self.admin_uid, "EMERGENCY_STOP"), res["skipped"])  # Global EMERGENCY_STOP=True protects LIVE

        # Verify User 1 got a SIMULATED trade; User 2 and Admin got 0 trades
        trades1 = database.get_all_trades(user_id=self.uid1)
        self.assertEqual(len(trades1), 1)
        self.assertEqual(trades1[0]["status"], "SIMULATED")
        self.assertEqual(len(database.get_all_trades(user_id=self.uid2)), 0)
        self.assertEqual(len(database.get_all_trades(user_id=self.admin_uid)), 0)

        # Part B: When armed LIVE user clears per-user emergency_stop=False (even if config.EMERGENCY_STOP=True at boot),
        # auto-trader records PENDING_SIGNATURE cleanly when no PRIVATE_KEY is configured.
        database.save_bot_setting("emergency_stop", False, user_id=self.admin_uid)
        config.PRIVATE_KEY = ""
        with patch("app.get_auto_trade_enabled_users", return_value=[self.admin_uid]), \
             patch("app.analyze_market", return_value=fake_market):
            res_live = app_module.run_auto_trader_cycle()
        self.assertIn((self.admin_uid, "PENDING_SIGNATURE"), res_live["skipped"])
        self.assertEqual(
            app_module.get_user_execution_status(self.admin_uid),
            "PENDING_SIGNATURE - METAMASK SIGNING REQUIRED",
        )
        self.assertEqual(
            app_module.user_execution_audit_logs[self.admin_uid][0]["status"],
            "PENDING_SIGNATURE",
        )

    # ============================================================
    # 4. AUDIT HARDENING FIXES (CONFIRM-LIVE, RPC-STATUS, PNL)
    # ============================================================

    def test_confirm_live_rejects_unset_contract_and_missing_event(self):
        client1, hdrs1 = self._login_client(self.uid1, "alice_step5")
        config.EMERGENCY_STOP = False
        database.save_bot_setting("emergency_stop", False, user_id=self.uid1)
        database.save_bot_setting("chain_id", 8453, user_id=self.uid1)

        orig_global_contract = getattr(config, "ARBITRAGE_CONTRACT_ADDRESS", "")
        orig_base_contract = config.CHAIN_REGISTRY[8453].get("arbitrage_contract", "")
        tx_hash = "0x" + "1" * 64
        mock_receipt = {
            "status": "0x1",
            "gasUsed": "0x249f0",
            "effectiveGasPrice": "0x3b9aca00",
            "to": "0xabcdefabcdefabcdefabcdefabcdefabcdefabcd",
            "logs": [],
        }
        try:
            config.ARBITRAGE_CONTRACT_ADDRESS = ""
            config.CHAIN_REGISTRY[8453]["arbitrage_contract"] = ""

            # 1. Missing expected_contract rejects even with client-supplied gross_profit/expected_profit
            with patch("dex_engine.rpc_call", return_value=mock_receipt):
                res_no_contract = client1.post(
                    "/api/trade/confirm-live",
                    json={
                        "tx_hash": tx_hash,
                        "chain_id": 8453,
                        "amount_in": 10.0,
                        "gross_profit": 5.0,
                        "expected_profit": 4.9,
                    },
                    headers=hdrs1,
                )
            self.assertEqual(res_no_contract.status_code, 400)
            self.assertEqual(res_no_contract.get_json()["status"], "CONTRACT_REQUIRED")
            self.assertEqual(len(database.get_all_trades(user_id=self.uid1)), 0)

            # 2. Matching contract address without ArbitrageExecuted event still rejects
            contract_addr = "0xabcdefabcdefabcdefabcdefabcdefabcdefabcd"
            database.save_user_contract_address(8453, contract_addr, user_id=self.uid1)
            with patch("dex_engine.rpc_call", return_value=mock_receipt):
                res_no_event = client1.post(
                    "/api/trade/confirm-live",
                    json={
                        "tx_hash": tx_hash,
                        "chain_id": 8453,
                        "amount_in": 10.0,
                        "gross_profit": 5.0,
                        "expected_profit": 4.9,
                    },
                    headers=hdrs1,
                )
            self.assertEqual(res_no_event.status_code, 400)
            self.assertEqual(res_no_event.get_json()["status"], "UNVERIFIED_ARBITRAGE_RECEIPT")
            self.assertEqual(len(database.get_all_trades(user_id=self.uid1)), 0)
        finally:
            config.ARBITRAGE_CONTRACT_ADDRESS = orig_global_contract
            config.CHAIN_REGISTRY[8453]["arbitrage_contract"] = orig_base_contract

    def test_rpc_status_redacts_secret_path_and_query_tokens(self):
        client = app_module.app.test_client()
        orig_rpc = config.RPC_URL
        try:
            config.RPC_URL = "https://user:pass@arb-mainnet.g.alchemy.com/v2/SUPER_SECRET_KEY_123?apiKey=XYZ"
            with patch("app.get_block_number", return_value=123456), patch("app.get_gas_price", return_value=(100000000, 0.1)):
                res = client.get("/api/rpc-status")
            self.assertEqual(res.status_code, 200)
            body = res.get_json()
            self.assertEqual(body["rpc_url"], "https://arb-mainnet.g.alchemy.com/***")
            self.assertNotIn("SUPER_SECRET_KEY_123", body["rpc_url"])
            self.assertNotIn("XYZ", body["rpc_url"])
            self.assertNotIn("user:pass", body["rpc_url"])
        finally:
            config.RPC_URL = orig_rpc

    def test_pnl_honors_per_user_live_mode_when_global_mode_is_mock(self):
        client1, _ = self._login_client(self.uid1, "alice_step5")
        config.TRADING_MODE = "MOCK"
        database.save_bot_setting("trading_mode", "LIVE", user_id=self.uid1)
        database.save_trade({
            "tx_hash": "0x" + "9" * 64,
            "chain_id": 8453,
            "buy_dex": "Uniswap_V2",
            "sell_dex": "SushiSwap_V2",
            "token_pair": "WETH/USDC",
            "amount_in": 10.0,
            "amount_out": 11.0,
            "gross_profit": 1.0,
            "net_profit": 0.9,
            "status": "CONFIRMED",
            "mode": "LIVE",
        }, user_id=self.uid1)

        res = client1.get("/api/pnl")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["mode"], "LIVE")
        self.assertEqual(data["total_trades"], 1)
        self.assertAlmostEqual(data["total_net_profit"], 0.9, places=4)

    def test_ui_auto_trade_toggle_executes_mock_cycle_without_explicit_symbol(self):
        """Regression test: fresh user / user missing 'symbol' in bot_settings who turns
        Emergency Stop OFF and toggles Auto-Trade ON via POST /api/auto-trade must execute
        a SIMULATED trade in MOCK mode (matching manual trade fallback behavior).
        """
        reg_user = database.register_user_atomic("fresh_auto_user", "fresh_auto@example.com", auth.hash_password("SecurePass123!"))
        fresh_uid = reg_user["id"]
        # Seeded defaults must keep fail-closed safety flags while providing valid chain_id & symbol
        seeded = database.load_all_bot_settings(user_id=fresh_uid)
        self.assertEqual(seeded.get("trading_mode"), "MOCK")
        self.assertFalse(seeded.get("auto_trade"))
        self.assertTrue(seeded.get("emergency_stop"))
        self.assertIn(int(seeded.get("chain_id")), config.CHAIN_REGISTRY)
        self.assertIn("/", str(seeded.get("symbol")))

        # Now test the exact production edge case (uid lacking 'symbol' in bot_settings, e.g. pre-fix accounts)
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM bot_settings WHERE user_id = ? AND key = 'symbol'", (fresh_uid,))
            conn.commit()
        finally:
            conn.close()

        client, hdrs = self._login_client(fresh_uid, "fresh_auto_user")
        r_es = client.post("/api/emergency-stop", json={"active": False}, headers=hdrs)
        self.assertEqual(r_es.status_code, 200)
        self.assertFalse(r_es.get_json()["emergency_stop"])

        r_at = client.post("/api/auto-trade", json={"enabled": True}, headers=hdrs)
        self.assertEqual(r_at.status_code, 200)
        at_json = r_at.get_json()
        self.assertTrue(at_json["auto_trade"])
        self.assertIn("AUTO-TRADING", at_json["execution_status"])

        cycle = app_module.run_auto_trader_cycle()
        self.assertTrue(cycle["ran"])
        self.assertIn(fresh_uid, cycle["executed"])
        trades = database.get_all_trades(user_id=fresh_uid)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["status"], "SIMULATED")
        self.assertEqual(trades[0]["mode"], "MOCK")

    def test_live_emergency_stop_unlock_via_dashboard_toggle(self):
        """Boot with config.EMERGENCY_STOP=True -> switch user to LIVE -> POST /api/emergency-stop (active=False)
        -> POST /api/live/arm -> POST /api/trade must NOT be rejected with BLOCKED_EMERGENCY_STOP;
        clicking Emergency Stop ON (active=True) immediately halts LIVE execution again.
        """
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True

        reg_user = database.register_user_atomic("live_unlock_user", "live_unlock@example.com", auth.hash_password("SecurePass123!"))
        uid = reg_user["id"]
        client, hdrs = self._login_client(uid, "live_unlock_user")

        # 1. Switch user to LIVE -> still blocked while per-user emergency_stop is True
        client.post("/api/settings", json={"trading_mode": "LIVE", "chain_id": 8453}, headers=hdrs)
        res_blocked_before = client.post("/api/trade", json={"trade_amount": 5.0}, headers=hdrs)
        self.assertEqual(res_blocked_before.status_code, 400)
        self.assertEqual(res_blocked_before.get_json()["status"], "BLOCKED_EMERGENCY_STOP")

        # 2. Explicitly toggle Emergency Stop OFF via POST /api/emergency-stop (active=False)
        res_off = client.post("/api/emergency-stop", json={"active": False}, headers=hdrs)
        self.assertEqual(res_off.status_code, 200)
        self.assertFalse(res_off.get_json()["emergency_stop"])

        # 3. Arm live trading via POST /api/live/arm (confirm_live=True)
        res_arm = client.post("/api/live/arm", json={"arm": True, "confirm_live": True}, headers=hdrs)
        self.assertEqual(res_arm.status_code, 200)
        self.assertTrue(res_arm.get_json()["live_trading_armed"])

        # 4. POST /api/trade must proceed past emergency stop and arming checks (never BLOCKED_EMERGENCY_STOP)
        res_live = client.post("/api/trade", json={"trade_amount": 5.0}, headers=hdrs)
        self.assertNotEqual(res_live.get_json().get("status"), "BLOCKED_EMERGENCY_STOP")
        self.assertNotIn("Emergency stop is active", res_live.get_json().get("message", ""))

        # 5. Re-enabling Emergency Stop ON immediately halts LIVE execution again
        res_on = client.post("/api/emergency-stop", json={"active": True}, headers=hdrs)
        self.assertEqual(res_on.status_code, 200)
        self.assertTrue(res_on.get_json()["emergency_stop"])
        self.assertFalse(res_on.get_json()["live_trading_armed"])
        res_blocked_after = client.post("/api/trade", json={"trade_amount": 5.0}, headers=hdrs)
        self.assertEqual(res_blocked_after.status_code, 400)
        self.assertEqual(res_blocked_after.get_json()["status"], "BLOCKED_EMERGENCY_STOP")

    # ============================================================
    # 5. ARBITRUM MULTI-DEX & MULTI-PAIR BEST-SPREAD SCANNER
    # ============================================================

    def test_arbitrum_config_and_router_selector_compatibility_guard(self):
        import dex_engine
        arb = config.CHAIN_REGISTRY[42161]
        self.assertIn("Uniswap_V2", arb["dexes"])
        self.assertIn("SushiSwap_V2", arb["dexes"])
        self.assertIn("PancakeSwap_V2", arb["dexes"])
        self.assertEqual(
            arb["routers"]["PancakeSwap_V2"].lower(),
            "0x8cfe327cec66d1c090dd72bd0ff11d690c33a2eb",
        )
        self.assertEqual(
            arb["factories"]["PancakeSwap_V2"].lower(),
            "0x02a84c1b3bbd7401a5f7fa98a384ebc70bb5749e",
        )
        for pair in ("WETH/USDC", "WETH/USDT", "USDC/USDT"):
            self.assertIn(pair, arb["supported_pairs"])
            self.assertIn(pair, arb["pairs"])

        # Selector verification rejects routers missing swapExactTokensForTokens (0x38ed1739), e.g. Camelot V2
        with patch("dex_engine.rpc_call", return_value="0x6080604052d06ca61f"):
            res_incompat = dex_engine.verify_v2_router_compatibility("0xc873fEcbd354f5A56E00E710B90EF4201db2448d", chain_id=42161)
        self.assertFalse(res_incompat["compatible"])
        self.assertFalse(res_incompat["has_swapExactTokensForTokens"])
        self.assertTrue(res_incompat["has_getAmountsOut"])

        with patch("dex_engine.rpc_call", return_value="0x608060405238ed1739d06ca61f"):
            res_compat = dex_engine.verify_v2_router_compatibility(arb["routers"]["PancakeSwap_V2"], chain_id=42161)
        self.assertTrue(res_compat["compatible"])

    def test_arbitrum_multipair_multidex_picks_highest_net_profit_and_exposes_top_opportunities(self):
        # Clear market cache before test
        arbitrage._MARKET_CACHE.clear()

        def fake_quotes(amount_usdt, base_sym="WETH", quote_sym="USDT", chain_id=None, trading_mode=None):
            pair = f"{base_sym}/{quote_sym}"
            if pair == "WETH/USDC":
                # Small spread (~0.5%)
                return {
                    "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 3000.0, "base_reserve": 5000.0, "quote_reserve": 15_000_000.0, "source": "simulated-pool"},
                    "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 3015.0, "base_reserve": 5000.0, "quote_reserve": 15_075_000.0, "source": "simulated-pool"},
                    "PancakeSwap_V2": {"dex": "PancakeSwap_V2", "spot_price": 3005.0, "base_reserve": 5000.0, "quote_reserve": 15_025_000.0, "source": "simulated-pool"},
                }
            if pair == "WETH/USDT":
                # Winning spread: Uniswap_V2 ($3000) -> PancakeSwap_V2 ($3090 = 3.0%!)
                return {
                    "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 3000.0, "base_reserve": 5000.0, "quote_reserve": 15_000_000.0, "source": "simulated-pool"},
                    "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 3030.0, "base_reserve": 5000.0, "quote_reserve": 15_150_000.0, "source": "simulated-pool"},
                    "PancakeSwap_V2": {"dex": "PancakeSwap_V2", "spot_price": 3090.0, "base_reserve": 5000.0, "quote_reserve": 15_450_000.0, "source": "simulated-pool"},
                }
            # USDC/USDT peg (~1.000 -> 1.012 = 1.2% spread)
            return {
                "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 1.0000, "base_reserve": 10_000_000.0, "quote_reserve": 10_000_000.0, "source": "simulated-pool"},
                "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 1.0120, "base_reserve": 10_000_000.0, "quote_reserve": 10_120_000.0, "source": "simulated-pool"},
                "PancakeSwap_V2": {"dex": "PancakeSwap_V2", "spot_price": 1.0020, "base_reserve": 10_000_000.0, "quote_reserve": 10_020_000.0, "source": "simulated-pool"},
            }

        with patch("arbitrage.get_all_dex_quotes", side_effect=fake_quotes), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.02, "gas_cost_usd": 0.005, "l2_gas_cost_usd": 0.005, "is_gas_acceptable": True}):
            scanned = arbitrage.scan_arbitrage_opportunities(custom_amount=10.0, chain_id=42161, trading_mode="MOCK")
            self.assertIsNotNone(scanned)
            self.assertEqual(scanned["best_route"]["token_pair"], "WETH/USDT")
            self.assertEqual(scanned["best_route"]["buy_dex"], "Uniswap_V2")
            self.assertEqual(scanned["best_route"]["sell_dex"], "PancakeSwap_V2")
            self.assertEqual(set(scanned["scanned_pairs"]), {"WETH/USDC", "WETH/USDT", "USDC/USDT", "ARB/USDC", "GMX/USDC", "PENDLE/USDC"})
            # 6 pairs * 3*2=6 directed DEX combinations = 36 total routes ranked descending
            self.assertEqual(len(scanned["opportunities"]), 36)
            self.assertLessEqual(len(scanned["top_opportunities"]), 10)
            profits = [o["net_profit_usdt"] for o in scanned["opportunities"]]
            self.assertEqual(profits, sorted(profits, reverse=True))

            # /api/market on Arbitrum exposes top_opportunities & winning route
            client1, _ = self._login_client(self.uid1, "alice_step5")
            database.save_bot_setting("chain_id", 42161, user_id=self.uid1)
            database.save_bot_setting("trading_mode", "MOCK", user_id=self.uid1)
            r_mkt = client1.get("/api/market?chain_id=42161")
            self.assertEqual(r_mkt.status_code, 200)
            j_mkt = r_mkt.get_json()
            self.assertIn("top_opportunities", j_mkt)
            self.assertEqual(j_mkt["data"]["best_route"]["sell_dex"], "PancakeSwap_V2")
            self.assertEqual(j_mkt["data"]["best_route"]["token_pair"], "WETH/USDT")

    def test_multipair_switching_persists_across_polls_and_executes_selected_pair_route(self):
        """Switching Arbitrum pair via /api/pair/switch or top_opportunities persists across /api/market polls,
        updates /api/market/all-pairs active badge (with 4-dec precision for USDC/USDT), and routes /api/trade accurately."""
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True
        arbitrage._MARKET_CACHE.clear()

        def fake_quotes(amount_usdt, base_sym="WETH", quote_sym="USDT", chain_id=None, trading_mode=None):
            pair = f"{base_sym}/{quote_sym}"
            if pair == "WETH/USDC":
                return {
                    "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 3000.0, "base_reserve": 5000.0, "quote_reserve": 15_000_000.0, "source": "simulated-pool"},
                    "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 3025.0, "base_reserve": 5000.0, "quote_reserve": 15_125_000.0, "source": "simulated-pool"},
                    "PancakeSwap_V2": {"dex": "PancakeSwap_V2", "spot_price": 3060.0, "base_reserve": 5000.0, "quote_reserve": 15_300_000.0, "source": "simulated-pool"},
                }
            if pair == "USDC/USDT":
                return {
                    "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 1.0005, "base_reserve": 10_000_000.0, "quote_reserve": 10_005_000.0, "source": "simulated-pool"},
                    "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 1.0155, "base_reserve": 10_000_000.0, "quote_reserve": 10_155_000.0, "source": "simulated-pool"},
                    "PancakeSwap_V2": {"dex": "PancakeSwap_V2", "spot_price": 1.0040, "base_reserve": 10_000_000.0, "quote_reserve": 10_040_000.0, "source": "simulated-pool"},
                }
            return {
                "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 3000.0, "base_reserve": 5000.0, "quote_reserve": 15_000_000.0, "source": "simulated-pool"},
                "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 3030.0, "base_reserve": 5000.0, "quote_reserve": 15_150_000.0, "source": "simulated-pool"},
                "PancakeSwap_V2": {"dex": "PancakeSwap_V2", "spot_price": 3120.0, "base_reserve": 5000.0, "quote_reserve": 15_600_000.0, "source": "simulated-pool"},
            }

        reg = database.register_user_atomic("pair_switch_user", "pairswitch@example.com", auth.hash_password("SecurePass123!"))
        uid = reg["id"]
        client, hdrs = self._login_client(uid, "pair_switch_user")
        client.post("/api/settings", json={"chain_id": 42161, "trading_mode": "MOCK", "emergency_stop": False}, headers=hdrs)

        with patch("arbitrage.get_all_dex_quotes", side_effect=fake_quotes), \
             patch("dex_engine.get_all_dex_quotes", side_effect=fake_quotes), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.02, "gas_cost_usd": 0.005, "l2_gas_cost_usd": 0.005, "is_gas_acceptable": True}), \
             patch("wallet_manager.get_wallet_balances", return_value={"is_connected": True, "wallet_address": "0x1111111111111111111111111111111111111111", "eth": 1.0, "usdt": 1000.0, "usdc": 1000.0, "total_stable_usdt": 2000.0, "total_equity_usdt": 5000.0}):
            # 1. Pin to USDC/USDT with specific route Uniswap_V2 -> SushiSwap_V2
            sw_res = client.post("/api/pair/switch", json={
                "symbol": "USDC/USDT",
                "chain_id": 42161,
                "buy_dex": "Uniswap_V2",
                "sell_dex": "SushiSwap_V2",
            }, headers=hdrs)
            self.assertEqual(sw_res.status_code, 200)
            sw_json = sw_res.get_json()
            self.assertTrue(sw_json["success"])
            self.assertEqual(sw_json["symbol"], "USDC/USDT")
            self.assertEqual(sw_json["pair_mode"], "manual")

            # 2. Polling /api/market?chain_id=42161 WITHOUT ?symbol= must NOT revert to WETH/USDT
            mkt_pinned = client.get("/api/market?chain_id=42161").get_json()
            self.assertEqual(mkt_pinned["pair_mode"], "manual")
            self.assertEqual(mkt_pinned["symbol"], "USDC/USDT")
            self.assertEqual(mkt_pinned["data"]["best_route"]["token_pair"], "USDC/USDT")
            self.assertEqual(mkt_pinned["data"]["best_route"]["buy_dex"], "Uniswap_V2")
            self.assertEqual(mkt_pinned["data"]["best_route"]["sell_dex"], "SushiSwap_V2")
            self.assertEqual(set(mkt_pinned["supported_pairs"]), {"WETH/USDC", "WETH/USDT", "USDC/USDT", "ARB/USDC", "GMX/USDC", "PENDLE/USDC"})

            # 3. /api/market/all-pairs highlights USDC/USDT as active and preserves 4-decimal stable pricing
            ap_json = client.get("/api/market/all-pairs?chain_id=42161").get_json()
            self.assertTrue(ap_json["success"])
            usdc_usdt_row = next(p for p in ap_json["pairs"] if p["pair"] == "USDC/USDT")
            self.assertTrue(usdc_usdt_row["is_active"])
            self.assertAlmostEqual(usdc_usdt_row["buy_price"], 1.0005, places=4)
            self.assertAlmostEqual(usdc_usdt_row["sell_price"], 1.0155, places=4)

            # 4. Manual trade executes the switched pair (USDC/USDT) & route
            tr_pinned = client.post("/api/trade", json={"trade_amount": 5.0}, headers=hdrs)
            self.assertEqual(tr_pinned.status_code, 200)
            tr_json = tr_pinned.get_json()
            self.assertTrue(tr_json["success"])
            self.assertEqual(tr_json["trade"]["token_pair"], "USDC/USDT")
            self.assertEqual(tr_json["trade"]["buy_dex"], "Uniswap_V2")
            self.assertEqual(tr_json["trade"]["sell_dex"], "SushiSwap_V2")

            # 5. Switch to WETH/USDC via explicit DEX override on /api/trade (Uniswap_V2 -> SushiSwap_V2 even though Pancake is higher)
            tr_explicit = client.post("/api/trade", json={
                "trade_amount": 5.0,
                "symbol": "WETH/USDC",
                "buy_dex": "Uniswap_V2",
                "sell_dex": "SushiSwap_V2",
            }, headers=hdrs)
            self.assertEqual(tr_explicit.status_code, 200)
            self.assertEqual(tr_explicit.get_json()["trade"]["token_pair"], "WETH/USDC")
            self.assertEqual(tr_explicit.get_json()["trade"]["sell_dex"], "SushiSwap_V2")

            # 6. Switch back to AUTO mode -> picks highest overall spread (WETH/USDT -> PancakeSwap_V2)
            sw_auto = client.post("/api/pair/switch", json={"symbol": "AUTO", "chain_id": 42161}, headers=hdrs)
            self.assertEqual(sw_auto.status_code, 200)
            self.assertEqual(sw_auto.get_json()["pair_mode"], "auto")
            mkt_auto = client.get("/api/market?chain_id=42161").get_json()
            self.assertEqual(mkt_auto["pair_mode"], "auto")
            self.assertEqual(mkt_auto["data"]["best_route"]["token_pair"], "WETH/USDT")
            self.assertEqual(mkt_auto["data"]["best_route"]["sell_dex"], "PancakeSwap_V2")

        # 7. Verify UI wiring for multi-pair dropdown, opportunity list, and Arbitrum PancakeSwap V2
        html_src = open(os.path.join(BASE_DIR, "templates", "index.html"), encoding="utf-8").read()
        js_src = open(os.path.join(BASE_DIR, "static", "app.js"), encoding="utf-8").read()
        self.assertIn('id="headerPairSelect"', html_src)
        self.assertIn('id="topOpportunitiesList"', html_src)
        self.assertIn("quickSwitchPair", js_src)
        self.assertIn("selectOpportunity", js_src)
        self.assertIn("currentPairEpoch", js_src)
        self.assertIn("0x8cFe327CEc66d1C090Dd72bd0FF11d690C33a2Eb", js_src)

    def test_arbitrum_expands_to_all_verified_v2_dexs_with_dynamic_dex_prices_and_ui_rendering(self):
        """Verify Arbitrum One (42161) configures >= 4 verified V2 DEXs, exposes all in /api/market & /api/prices dex_prices,
        evaluates all pairwise routes across WETH/USDC, WETH/USDT, USDC/USDT, and removes hardcoded 2-DEX UI limits."""
        import dex_engine
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True
        arbitrage._MARKET_CACHE.clear()

        arb = config.CHAIN_REGISTRY[42161]
        expected_dexes = [
            "Uniswap_V2", "SushiSwap_V2", "PancakeSwap_V2", "PancakeSwap_V3", "Uniswap_V3",
            "Camelot_V3", "Swapr_V2", "ZyberSwap_V2", "Arbswap_V2", "ArbiDex_V2", "Elk_V2", "OreoSwap_V2", "DeltaSwap_V2",
        ]
        self.assertGreaterEqual(len(arb["dexes"]), 13)
        for d in expected_dexes:
            self.assertIn(d, arb["dexes"])
            self.assertTrue(config.is_valid_ethereum_address(arb["routers"][d]))
            if d in arb["factories"]:
                self.assertTrue(config.is_valid_ethereum_address(arb["factories"][d]))

        is_valid, reason, valid_list = config.validate_chain_dex_routers(42161)
        self.assertTrue(is_valid, reason)
        self.assertGreaterEqual(len(valid_list), 13)

        with patch("dex_engine.rpc_call", return_value="0x608060405238ed1739d06ca61f"):
            for d in ("Swapr_V2", "ZyberSwap_V2", "Arbswap_V2", "ArbiDex_V2", "Elk_V2", "OreoSwap_V2", "DeltaSwap_V2"):
                vc = dex_engine.verify_v2_router_compatibility(arb["routers"][d], chain_id=42161)
                self.assertTrue(vc["compatible"])

        with patch("dex_engine._is_mock_mode", return_value=True), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.02, "gas_cost_usd": 0.005, "l2_gas_cost_usd": 0.005, "is_gas_acceptable": True}):
            scanned = arbitrage.scan_arbitrage_opportunities(custom_amount=10.0, chain_id=42161, trading_mode="MOCK")
            self.assertIsNotNone(scanned)
            self.assertGreaterEqual(len(scanned["dex_prices"]), 13)
            self.assertEqual(set(scanned["scanned_pairs"]), {"WETH/USDC", "WETH/USDT", "USDC/USDT", "ARB/USDC", "GMX/USDC", "PENDLE/USDC"})
            self.assertGreater(len(scanned["opportunities"]), 0)
            self.assertLessEqual(len(scanned["opportunities"]), 6 * 13 * 12)

            client, hdrs = self._login_client(self.uid1, "alice_step5")
            client.post("/api/settings", json={"chain_id": 42161, "trading_mode": "MOCK"}, headers=hdrs)

            s_json = client.get("/api/settings").get_json()["settings"]
            self.assertGreaterEqual(len(s_json["supported_dexes"]), 4)
            self.assertIn("Swapr_V2", s_json["supported_dexes"])

            mkt_json = client.get("/api/market?chain_id=42161").get_json()
            self.assertTrue(mkt_json["success"])
            self.assertGreaterEqual(len(mkt_json["dex_prices"]), 4)
            self.assertGreaterEqual(len(mkt_json["summary"]["wallet_status"]), 4)
            for d in expected_dexes:
                self.assertIn(d, mkt_json["dex_prices"])
                self.assertGreater(mkt_json["dex_prices"][d]["spot_price"], 0.0)

            p_json = client.get("/api/prices?chain_id=42161&symbol=WETH/USDC").get_json()
            self.assertTrue(p_json["success"])
            self.assertGreaterEqual(len(p_json["dex_prices"]), 4)
            for d in expected_dexes:
                self.assertIn(d, p_json["dex_prices"])

        html_src = open(os.path.join(BASE_DIR, "templates", "index.html"), encoding="utf-8").read()
        js_src = open(os.path.join(BASE_DIR, "static", "app.js"), encoding="utf-8").read()
        for el_id in ('id="dynamicDexTickers"', 'id="dynamicPoolsGrid"', 'id="dexComparisonTableBody"', 'id="buyDexSelect"', 'id="sellDexSelect"'):
            self.assertIn(el_id, html_src)
        for js_sym in ("buildOrderedDexEntries", "populateDexSelectors", "onDexRouteSelectChange", "0x530476d5583724A89c8841eB6Da76E7Af4C0F17E", "0x16e71B13fE6079B4312063F7E81F76d165Ad32Ad", "0xD01319F4b65b79124549dE409D36F25e04B3e551", "0x7238FB45146BD8FcB2c463Dc119A53494be57Aac", "0x0A2e5A3Dc2f74E5Bfaf0Bf90685A5A899f379Cb0", "0x38eEd6a71A4ddA9d7f776946e3cfa4ec43781AE6", "0x5FbE219e88f6c6F214Ce6f5B1fcAa0294F31aE1b"):
            self.assertIn(js_sym, js_src)

    def test_arbitrum_niche_dexs_and_triangular_eth_usdt_usdc_scanner(self):
        """Verify ArbiDex_V2 & Elk_V2 config + triangular WETH<->USDT<->USDC scanner detects hidden 3-token cross-DEX spreads."""
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True
        arbitrage._MARKET_CACHE.clear()

        def fake_tri_quotes(amount_usdt, base_sym="WETH", quote_sym="USDT", chain_id=None, trading_mode=None):
            pair = f"{base_sym}/{quote_sym}"
            if pair == "WETH/USDT":
                # Flat across Uni/Sushi (both 3000), while Elk_V2 discounts WETH at 2925
                return {
                    "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 3000.0, "base_reserve": 5000.0, "quote_reserve": 15_000_000.0, "source": "simulated-pool"},
                    "Elk_V2": {"dex": "Elk_V2", "spot_price": 2925.0, "base_reserve": 5000.0, "quote_reserve": 14_625_000.0, "source": "simulated-pool"},
                }
            if pair == "WETH/USDC":
                # ArbiDex_V2 prices WETH at 3030 USDC
                return {
                    "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 3000.0, "base_reserve": 5000.0, "quote_reserve": 15_000_000.0, "source": "simulated-pool"},
                    "ArbiDex_V2": {"dex": "ArbiDex_V2", "spot_price": 3030.0, "base_reserve": 5000.0, "quote_reserve": 15_150_000.0, "source": "simulated-pool"},
                }
            if pair == "USDC/USDT":
                # USDC/USDT slightly above peg on Uniswap_V2 (1.005)
                return {
                    "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 1.0050, "base_reserve": 10_000_000.0, "quote_reserve": 10_050_000.0, "source": "simulated-pool"},
                    "ArbiDex_V2": {"dex": "ArbiDex_V2", "spot_price": 1.0000, "base_reserve": 10_000_000.0, "quote_reserve": 10_000_000.0, "source": "simulated-pool"},
                }
            return {}

        with patch("arbitrage.get_all_dex_quotes", side_effect=fake_tri_quotes), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.02, "gas_cost_usd": 0.005, "l2_gas_cost_usd": 0.005, "is_gas_acceptable": True}):
            scanned = arbitrage.scan_arbitrage_opportunities(custom_amount=10.0, chain_id=42161, trading_mode="MOCK")
            self.assertIsNotNone(scanned)
            tri_list = scanned.get("triangular_opportunities", [])
            self.assertGreater(len(tri_list), 0)
            top_tri = tri_list[0]
            self.assertTrue(top_tri["is_triangular"])
            self.assertEqual(top_tri["route_type"], "TRIANGULAR")
            self.assertEqual(top_tri["buy_dex"], "Elk_V2")
            self.assertEqual(top_tri["mid_dex"], "ArbiDex_V2")
            self.assertEqual(top_tri["sell_dex"], "Uniswap_V2")
            self.assertGreater(top_tri["spread_pct"], 3.0)
            self.assertGreater(top_tri["net_profit_usdt"], 0.20)

            client, hdrs = self._login_client(self.uid1, "alice_step5")
            client.post("/api/settings", json={"chain_id": 42161, "trading_mode": "MOCK"}, headers=hdrs)
            mkt = client.get("/api/market?chain_id=42161").get_json()
            self.assertTrue(mkt["success"])
            self.assertIn("triangular_opportunities", mkt)
            self.assertGreater(len(mkt["triangular_opportunities"]), 0)
            # Top opportunities list is sorted descending by net_profit_usdt
            top_profits = [o["net_profit_usdt"] for o in mkt["top_opportunities"]]
            self.assertEqual(top_profits, sorted(top_profits, reverse=True))

    def test_arbitrum_thin_pool_optimal_trade_sizer_and_market_recommendations(self):
        """Reserve-aware optimal_trade_amount picks fractional cap (10%/25%/50% vs 100%) on thin niche pools
        and surfaces recommended_amount_usdt, spread_pct, and net_profit_usdt in /api/market & top_opportunities."""
        import dex_engine
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True
        arbitrage._MARKET_CACHE.clear()

        # Thin niche pool ($400 liquidity) with 4% spot spread:
        # At $20 (100%), constant-product impact (~9% combined) loses money, while $2 (10%) or $5 (25%) is profitable!
        thin_buy = {"dex": "OreoSwap_V2", "spot_price": 2940.0, "base_reserve": 0.136054, "quote_reserve": 400.0, "source": "simulated-pool"}
        thin_sell = {"dex": "DeltaSwap_V2", "spot_price": 3060.0, "base_reserve": 0.130719, "quote_reserve": 400.0, "source": "simulated-pool"}

        opt = dex_engine.estimate_optimal_trade_amount(
            buy_q=thin_buy,
            sell_q=thin_sell,
            max_trade_amount=20.0,
            gas_cost_usdt=0.005,
            fee_pct=0.30,
        )
        self.assertLessEqual(opt["recommended_amount_usdt"], 20.0)
        self.assertIn(opt["recommended_amount_usdt"], (2.0, 5.0))
        self.assertGreater(opt["optimal_net_profit_usdt"], 0.0)

        def fake_thin_quotes(amount_usdt, base_sym="WETH", quote_sym="USDT", chain_id=None, trading_mode=None):
            return {
                "OreoSwap_V2": thin_buy,
                "DeltaSwap_V2": thin_sell,
            }

        client, hdrs = self._login_client(self.uid1, "alice_step5")
        client.post("/api/settings", json={"chain_id": 42161, "trading_mode": "MOCK", "max_trade_amount": 20.0}, headers=hdrs)

        with patch("arbitrage.get_all_dex_quotes", side_effect=fake_thin_quotes), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.02, "gas_cost_usd": 0.005, "l2_gas_cost_usd": 0.005, "is_gas_acceptable": True}):
            mkt = client.get("/api/market?chain_id=42161").get_json()
            self.assertTrue(mkt["success"])
            self.assertIn("recommended_amount_usdt", mkt)
            self.assertIn("optimal_trade_amount", mkt)
            self.assertIn(mkt["recommended_amount_usdt"], (2.0, 5.0))
            self.assertLessEqual(mkt["recommended_amount_usdt"], 20.0)
            top0 = mkt["top_opportunities"][0]
            self.assertIn("recommended_amount_usdt", top0)
            self.assertIn("spread_pct", top0)
            self.assertIn("net_profit_usdt", top0)

    def test_arbitrum_all_10_dexs_always_exposed_with_alt_pair_fallback(self):
        """Even when WETH/USDC only has 4 liquid pools while niche DEXs only have WETH/USDT pools,
        /api/market and /api/prices must return all 10 Arbitrum DEXs in dex_prices with ACTIVE/ALT_PAIR metadata."""
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True
        arbitrage._MARKET_CACHE.clear()

        usdc_only_4 = {
            "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 3000.0, "base_reserve": 5000.0, "quote_reserve": 15_000_000.0, "source": "on-chain-rpc"},
            "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 3010.0, "base_reserve": 5000.0, "quote_reserve": 15_050_000.0, "source": "on-chain-rpc"},
            "Swapr_V2": {"dex": "Swapr_V2", "spot_price": 3005.0, "base_reserve": 5000.0, "quote_reserve": 15_025_000.0, "source": "on-chain-rpc"},
            "ZyberSwap_V2": {"dex": "ZyberSwap_V2", "spot_price": 3015.0, "base_reserve": 5000.0, "quote_reserve": 15_075_000.0, "source": "on-chain-rpc"},
        }
        usdt_niche_6 = {
            "PancakeSwap_V2": {"dex": "PancakeSwap_V2", "spot_price": 3012.0, "base_reserve": 100.0, "quote_reserve": 301_200.0, "source": "on-chain-rpc"},
            "Arbswap_V2": {"dex": "Arbswap_V2", "spot_price": 3022.0, "base_reserve": 100.0, "quote_reserve": 302_200.0, "source": "on-chain-rpc"},
            "ArbiDex_V2": {"dex": "ArbiDex_V2", "spot_price": 3040.0, "base_reserve": 100.0, "quote_reserve": 304_000.0, "source": "on-chain-rpc"},
            "Elk_V2": {"dex": "Elk_V2", "spot_price": 2970.0, "base_reserve": 100.0, "quote_reserve": 297_000.0, "source": "on-chain-rpc"},
            "OreoSwap_V2": {"dex": "OreoSwap_V2", "spot_price": 3018.0, "base_reserve": 100.0, "quote_reserve": 301_800.0, "source": "on-chain-rpc"},
            "DeltaSwap_V2": {"dex": "DeltaSwap_V2", "spot_price": 3055.0, "base_reserve": 100.0, "quote_reserve": 305_500.0, "source": "on-chain-rpc"},
        }

        def fake_partial_quotes(amount_usdt, base_sym="WETH", quote_sym="USDT", chain_id=None, trading_mode=None):
            pair = f"{base_sym}/{quote_sym}"
            if pair == "WETH/USDC":
                return dict(usdc_only_4)
            if pair == "WETH/USDT":
                return {**usdc_only_4, **usdt_niche_6}
            return {
                "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 1.0000, "base_reserve": 1_000_000.0, "quote_reserve": 1_000_000.0, "source": "on-chain-rpc"},
                "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 1.0010, "base_reserve": 1_000_000.0, "quote_reserve": 1_001_000.0, "source": "on-chain-rpc"},
            }

        client, hdrs = self._login_client(self.uid1, "alice_step5")
        client.post("/api/settings", json={"chain_id": 42161, "trading_mode": "MOCK"}, headers=hdrs)

        with patch("arbitrage.get_all_dex_quotes", side_effect=fake_partial_quotes), \
             patch("dex_engine.get_all_dex_quotes", side_effect=fake_partial_quotes), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.02, "gas_cost_usd": 0.005, "l2_gas_cost_usd": 0.005, "is_gas_acceptable": True}):
            mkt = client.get("/api/market?chain_id=42161&symbol=WETH/USDC").get_json()
            self.assertTrue(mkt["success"])
            self.assertEqual(len(mkt["dex_prices"]), 13)
            self.assertEqual(len(mkt["summary"]["wallet_status"]), 13)
            for d in ("Uniswap_V2", "SushiSwap_V2", "Swapr_V2", "ZyberSwap_V2"):
                self.assertEqual(mkt["dex_prices"][d]["status"], "ACTIVE")
                self.assertEqual(mkt["dex_prices"][d]["available_pair"], "WETH/USDC")
            for d in ("PancakeSwap_V2", "Arbswap_V2", "ArbiDex_V2", "Elk_V2", "OreoSwap_V2", "DeltaSwap_V2"):
                self.assertEqual(mkt["dex_prices"][d]["status"], "ALT_PAIR")
                self.assertEqual(mkt["dex_prices"][d]["available_pair"], "WETH/USDT")
                self.assertGreater(mkt["dex_prices"][d]["spot_price"], 0.0)

            p_json = client.get("/api/prices?chain_id=42161&symbol=WETH/USDC").get_json()
            self.assertTrue(p_json["success"])
            self.assertEqual(len(p_json["dex_prices"]), 13)
            self.assertEqual(p_json["dex_prices"]["Elk_V2"]["status"], "ALT_PAIR")
            self.assertEqual(p_json["dex_prices"]["OreoSwap_V2"]["available_pair"], "WETH/USDT")

        js_src = open(os.path.join(BASE_DIR, "static", "app.js"), encoding="utf-8").read()
        self.assertIn("ALT_PAIR", js_src)
        self.assertIn("available_pair", js_src)
        self.assertNotIn("orderedDexes.slice(0, 4)", js_src)

    def test_arbitrum_missing_pair_negative_caching_no_fallback_retry_and_usdce_support(self):
        """Verify 15m (900s) negative caching on pair=None and negligible liquidity, zero fallback retries or log spam
        in get_all_dex_quotes(), zero redundant RPCs in analyze_market(), and Arbitrum USDC.e pairs + triangular routes."""
        import io
        import contextlib
        import dex_engine

        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True
        dex_engine._PAIR_ADDRESS_CACHE.clear()
        dex_engine._MISSING_PAIR_CACHE.clear()
        arbitrage._MARKET_CACHE.clear()

        self.assertEqual(dex_engine._MISSING_PAIR_CACHE_TTL, 900.0)

        # 1. get_pair_address negative-caches address(0) (pair=None) so repeated polls make 0 extra RPC calls
        rpc_calls = []

        def fake_eth_call_zero(to_address, calldata, block="latest", chain_id=None):
            rpc_calls.append((to_address, calldata))
            return "0x" + ("0" * 64)

        with patch("dex_engine.eth_call", side_effect=fake_eth_call_zero):
            p1 = dex_engine.get_pair_address("Elk_V2", "WETH", "USDC", chain_id=42161)
            p2 = dex_engine.get_pair_address("Elk_V2", "WETH", "USDC", chain_id=42161)
        self.assertIsNone(p1)
        self.assertIsNone(p2)
        self.assertEqual(len(rpc_calls), 1)
        self.assertGreater(len(dex_engine._MISSING_PAIR_CACHE), 0)

        # 2. get_all_dex_quotes does NOT run sequential fallback retry on pair=None or negligible liquidity, nor print spam
        attempts = {}

        def fake_single_dex_quote(dex_name, amount_usdt, base_sym="WETH", quote_sym="USDT", chain_id=None, trading_mode=None):
            attempts[dex_name] = attempts.get(dex_name, 0) + 1
            if dex_name in ("Elk_V2", "OreoSwap_V2"):
                raise RuntimeError(f"On-chain reserves unavailable for {dex_name} {base_sym}/{quote_sym} (pair=None).")
            if dex_name == "PancakeSwap_V2":
                raise RuntimeError(f"{dex_name} {base_sym}/{quote_sym} pool has negligible liquidity (0.01 / 5.0); skipping.")
            return {
                "dex": dex_name,
                "spot_price": 3000.0,
                "buy_price": 3000.0,
                "sell_price": 3000.0,
                "base_reserve": 100.0,
                "quote_reserve": 300_000.0,
                "buy_price_impact_pct": 0.01,
                "sell_price_impact_pct": 0.01,
                "source": "on-chain-rpc",
            }

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), \
             patch("dex_engine.get_dex_quote", side_effect=fake_single_dex_quote):
            quotes_out = dex_engine.get_all_dex_quotes(10.0, "WETH", "USDC", chain_id=42161, trading_mode="LIVE")

        stdout_txt = buf.getvalue()
        self.assertEqual(attempts.get("Elk_V2"), 1)
        self.assertEqual(attempts.get("OreoSwap_V2"), 1)
        self.assertEqual(attempts.get("PancakeSwap_V2"), 1)
        self.assertNotIn("Elk_V2", quotes_out)
        self.assertNotIn("Parallel quote error", stdout_txt)
        self.assertNotIn("Fallback quote error", stdout_txt)

        # 3. Negligible-liquidity pools are negative-cached for 900s in LIVE mode
        res_calls = []

        def fake_fetch_reserves(pair_addr, chain_id=None):
            res_calls.append(pair_addr)
            return (int(0.001 * 1e18), int(2.0 * 1e6), 1700000000)

        with patch("dex_engine.get_pair_address", return_value="0x1111111111111111111111111111111111111111"), \
             patch("dex_engine.fetch_pair_reserves", side_effect=fake_fetch_reserves), \
             patch("dex_engine.eth_call", return_value="0x" + ("0" * 24) + "82af49447d8a07e3bd95bd0d56f35241523fbab1"), \
             patch("dex_engine.get_token_decimals", side_effect=[18, 6]):
            with self.assertRaises(RuntimeError):
                dex_engine.get_dex_reserves("PancakeSwap_V2", "WETH", "USDC", chain_id=42161, trading_mode="LIVE")
            with self.assertRaises(RuntimeError):
                dex_engine.get_dex_reserves("PancakeSwap_V2", "WETH", "USDC", chain_id=42161, trading_mode="LIVE")
        self.assertEqual(len(res_calls), 1)

        # 4. analyze_market reuses scanned pair quotes without redundant enrich_dex_prices_for_chain queries
        scan_pairs_seen = []

        def fake_scan_quotes(amount_usdt, base_sym="WETH", quote_sym="USDT", chain_id=None, trading_mode=None):
            pair = f"{base_sym}/{quote_sym}"
            scan_pairs_seen.append(pair)
            if pair == "WETH/USDC":
                return {
                    "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 3000.0, "base_reserve": 5000.0, "quote_reserve": 15_000_000.0, "source": "simulated-pool"},
                    "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 3030.0, "base_reserve": 5000.0, "quote_reserve": 15_150_000.0, "source": "simulated-pool"},
                }
            if pair == "WETH/USDT":
                return {
                    "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 3000.0, "base_reserve": 5000.0, "quote_reserve": 15_000_000.0, "source": "simulated-pool"},
                    "Elk_V2": {"dex": "Elk_V2", "spot_price": 2930.0, "base_reserve": 5000.0, "quote_reserve": 14_650_000.0, "source": "simulated-pool"},
                }
            if pair == "USDC/USDT":
                return {
                    "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 1.0040, "base_reserve": 5_000_000.0, "quote_reserve": 5_020_000.0, "source": "simulated-pool"},
                }
            return {}

        with patch("arbitrage.get_all_dex_quotes", side_effect=fake_scan_quotes), \
             patch("dex_engine.get_all_dex_quotes", side_effect=fake_scan_quotes), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.02, "gas_cost_usd": 0.005, "l2_gas_cost_usd": 0.005, "is_gas_acceptable": True}):
            res = arbitrage.analyze_market(custom_amount=10.0, chain_id=42161, trading_mode="MOCK")
        self.assertIsNotNone(res)
        # Exactly 6 calls (one per active Arbitrum pair), zero redundant alt-pair fetches and zero USDC.e
        self.assertEqual(len(scan_pairs_seen), 6)
        self.assertEqual(set(scan_pairs_seen), {"WETH/USDC", "WETH/USDT", "USDC/USDT", "ARB/USDC", "GMX/USDC", "PENDLE/USDC"})
        tri_pairs = {t["token_pair"] for t in (res.get("triangular_opportunities") or [])}
        self.assertTrue("WETH/USDT/USDC" in tri_pairs or "WETH/USDC/USDT" in tri_pairs)
        for t_opp in (res.get("triangular_opportunities") or []):
            self.assertFalse(t_opp.get("requires_weth_balance"))
            self.assertIn(t_opp.get("funding_token"), ("USDC", "USDT"))

        # 5. Config & frontend expose the 6 active Arbitrum pairs (no USDC.e pairs)
        arb = config.CHAIN_REGISTRY[42161]
        expected_arb_pairs = ["WETH/USDC", "WETH/USDT", "USDC/USDT", "ARB/USDC", "GMX/USDC", "PENDLE/USDC"]
        self.assertEqual(list(config.PAIRS.keys()), expected_arb_pairs)
        self.assertEqual(arb["supported_pairs"], expected_arb_pairs)
        self.assertNotIn("WETH/USDC.e", arb["supported_pairs"])
        self.assertNotIn("USDC.e/USDT", arb["supported_pairs"])
        js_src = open(os.path.join(BASE_DIR, "static", "app.js"), encoding="utf-8").read()
        html_src = open(os.path.join(BASE_DIR, "templates", "index.html"), encoding="utf-8").read()
        self.assertNotIn("WETH/USDC.e", html_src)
        self.assertNotIn("USDC.e/USDT", html_src)
        self.assertNotIn("0xFF970A61A04b1cA14834A43f5dE4533eBDDB5CC8", js_src)

        # 6. Wallet readiness passes with 0 WETH when native ETH gas >= 0.0015 and USDC/USDT funded & approved
        import wallet_manager
        with patch("wallet_manager.get_wallet_balances", return_value={
            "is_connected": True, "wallet_address": "0x1111111111111111111111111111111111111111",
            "eth": 0.005, "weth": 0.0, "usdc": 25.0, "usdt": 25.0,
        }), patch("wallet_manager.check_token_allowance", return_value=100.0):
            ready = wallet_manager.check_stablecoin_wallet_readiness(
                "0x1111111111111111111111111111111111111111",
                "0x2222222222222222222222222222222222222222",
                quote_sym="USDC",
                required_amount=10.0,
                chain_id=42161,
            )
            self.assertTrue(ready["ok"])
            self.assertEqual(ready["weth_balance"], 0.0)
            self.assertFalse(ready["requires_weth_balance"])

    def test_arbitrum_pancake_v3_uniswap_v3_fee_tier_math_quote_only_and_weth_wrapper_ui(self):
        """Verify PancakeSwap_V3 & Uniswap_V3 multi-tier QuoterV2 quotes, exact 0.01%/0.05% vs 0.30% profit math,
        QUOTE_ONLY fail-closed safety until V3ToV2RouterAdapter is set, and dashboard ETH<->WETH wrap/unwrap/approve UI."""
        import dex_engine
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True
        dex_engine._PAIR_ADDRESS_CACHE.clear()
        dex_engine._MISSING_PAIR_CACHE.clear()
        arbitrage._MARKET_CACHE.clear()

        # 1. Verify Arbitrum V3 configs (QuoterV2, SwapRouter, fee tiers [100, 500, 3000]) + adapter contract file
        arb = config.CHAIN_REGISTRY[42161]
        self.assertIn("PancakeSwap_V3", arb["dexes"])
        self.assertIn("Uniswap_V3", arb["dexes"])
        self.assertEqual(arb["v3_protocols"]["PancakeSwap_V3"]["quoter_v2"], "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997")
        self.assertEqual(arb["v3_protocols"]["PancakeSwap_V3"]["swap_router"], "0x1b81D678ffb9C0263b24A97847620C99d213eB14")
        self.assertEqual(arb["v3_protocols"]["Uniswap_V3"]["quoter_v2"], "0x61fFE014bA17989E743c5F6cB21bF9697530B21e")
        self.assertEqual(arb["v3_protocols"]["Uniswap_V3"]["swap_router"], "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45")
        self.assertEqual(arb["v3_protocols"]["PancakeSwap_V3"]["fee_tiers"], [100, 500, 3000])
        self.assertEqual(arb["v3_protocols"]["Uniswap_V3"]["fee_tiers"], [100, 500, 3000])

        adapter_sol = open(os.path.join(BASE_DIR, "contracts", "V3ToV2RouterAdapter.sol"), encoding="utf-8").read()
        self.assertIn("swapExactTokensForTokens", adapter_sol)
        self.assertIn("getAmountsOut", adapter_sol)
        self.assertIn("exactInputSingle", adapter_sol)

        # 2. QuoterV2 tier selector picks best output across [100, 500, 3000] (here 500 bps = 0.05%)
        def fake_v3_eth_call(to_address, calldata, block="latest", chain_id=None):
            if to_address.lower() == "0xb048bbc1ee6b733fffcfb9e9cef7375518e25997":
                # Reverse quote (WETH -> USDC) vs Forward quote (USDC -> WETH)
                fee_hex = calldata[-128:-64]
                fee_val = int(fee_hex, 16)
                token_in_hex = "0x" + calldata[10:74][-40:].lower()
                if token_in_hex == arb["tokens"]["USDC"]["address"].lower():
                    # For 100 USDC: 100 bps => 0.0332 WETH, 500 bps => 0.0335 WETH (best), 3000 bps => 0.0330 WETH
                    mapping = {100: int(0.0332 * 1e18), 500: int(0.0335 * 1e18), 3000: int(0.0330 * 1e18)}
                    return "0x" + hex(mapping.get(fee_val, 0))[2:].zfill(64)
                # Reverse leg WETH -> USDC
                return "0x" + hex(int(100.2 * 1e6))[2:].zfill(64)
            return "0x"

        with patch("dex_engine.eth_call", side_effect=fake_v3_eth_call), \
             patch.dict(os.environ, {"PANCAKESWAP_V3_ADAPTER_ADDRESS": "", "ARB_PANCAKESWAP_V3_ADAPTER": ""}), \
             patch.dict(arb["v3_protocols"]["PancakeSwap_V3"], {"adapter_address": ""}):
            q_cake_v3 = dex_engine.fetch_v3_quote("PancakeSwap_V3", 100.0, "WETH", "USDC", chain_id=42161, trading_mode="LIVE")
        self.assertEqual(q_cake_v3["fee_tier_bps"], 500)
        self.assertAlmostEqual(q_cake_v3["fee_pct"], 0.05, places=4)
        self.assertTrue(q_cake_v3["is_v3"])
        self.assertEqual(q_cake_v3["execution_status"], "QUOTE_ONLY")
        self.assertEqual(q_cake_v3["source"], "on-chain-rpc")

        # 3. Fee-tier-aware net profit math: 0.01% + 0.05% V3<->V3 (0.06% fee) yields higher net profit than 0.30%+0.30% V2 (0.60% fee)
        buy_v3 = {"dex": "Uniswap_V3", "spot_price": 3000.0, "base_reserve": 5000.0, "quote_reserve": 15_000_000.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "QUOTE_ONLY"}
        sell_v3 = {"dex": "PancakeSwap_V3", "spot_price": 3015.0, "base_reserve": 5000.0, "quote_reserve": 15_075_000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "QUOTE_ONLY"}
        buy_v2 = {"dex": "Uniswap_V2", "spot_price": 3000.0, "base_reserve": 5000.0, "quote_reserve": 15_000_000.0, "fee_pct": 0.30, "fee_tier_bps": 3000, "is_v3": False}
        sell_v2 = {"dex": "SushiSwap_V2", "spot_price": 3015.0, "base_reserve": 5000.0, "quote_reserve": 15_075_000.0, "fee_pct": 0.30, "fee_tier_bps": 3000, "is_v3": False}

        with patch("arbitrage.config.CHAIN_ID", 42161), patch("arbitrage.config.TRADING_MODE", "MOCK"):
            res_v3 = arbitrage._calculate_net_profit(100.0, buy_v3, sell_v3, gas_price_gwei=0.02, eth_price_usdt=3000.0)
            res_v2 = arbitrage._calculate_net_profit(100.0, buy_v2, sell_v2, gas_price_gwei=0.02, eth_price_usdt=3000.0)
        self.assertTrue(res_v3["is_profitable"])
        self.assertFalse(res_v2["is_profitable"])
        self.assertGreater(res_v3["net_profit_usdt"], res_v2["net_profit_usdt"])

        # 4. QUOTE_ONLY blocks LIVE execution unless adapter address is configured, then permits building params
        client, hdrs = self._login_client(self.uid1, "alice_step5")
        database.save_bot_setting("chain_id", 42161, user_id=self.uid1)
        database.save_bot_setting("trading_mode", "LIVE", user_id=self.uid1)
        database.save_bot_setting("emergency_stop", False, user_id=self.uid1)
        database.save_bot_setting("live_trading_armed", True, user_id=self.uid1)

        with patch.object(config, "EMERGENCY_STOP", False), \
             patch.dict(os.environ, {"PANCAKESWAP_V3_ADAPTER_ADDRESS": "", "ARB_PANCAKESWAP_V3_ADAPTER": ""}), \
             patch.dict(arb["v3_protocols"]["PancakeSwap_V3"], {"adapter_address": ""}):
            blocked_res = dex_engine.execute_atomic_trade({
                "user_id": self.uid1,
                "chain_id": 42161,
                "trading_mode": "LIVE",
                "buy_dex": "PancakeSwap_V3",
                "sell_dex": "SushiSwap_V2",
                "token_pair": "WETH/USDC",
                "amount_in": 5.0,
            })
        self.assertFalse(blocked_res["success"])
        self.assertEqual(blocked_res["status"], "V3_ADAPTER_REQUIRED")

        with patch.dict(os.environ, {"PANCAKESWAP_V3_ADAPTER_ADDRESS": "0x1234567890123456789012345678901234567890"}):
            self.assertTrue(config.is_v3_adapter_configured("PancakeSwap_V3", chain_id=42161))
            self.assertEqual(config.resolve_v3_adapter_address("PancakeSwap_V3", chain_id=42161), "0x1234567890123456789012345678901234567890")

        # 5. Dashboard ETH <-> WETH Wrap / Unwrap / Approve WETH UI wiring + 0.0015 ETH gas reserve guard
        html_src = open(os.path.join(BASE_DIR, "templates", "index.html"), encoding="utf-8").read()
        js_src = open(os.path.join(BASE_DIR, "static", "app.js"), encoding="utf-8").read()
        for el_id in ('id="wethWrapperControls"', 'id="wrapEthAmountInput"', 'id="btnWrapEth"', 'id="btnUnwrapWeth"', 'id="btnApproveWeth"', 'id="wethAllowanceBadge"', 'id="wrapCardEthBal"', 'id="wrapCardWethBal"'):
            self.assertIn(el_id, html_src)
        for js_tok in ("wrapEthToWeth", "unwrapWethToEth", "approveWethForContract", "MIN_ETH_GAS_RESERVE", "0.0015", "deposit() payable", "withdraw(uint256 wad)", "PancakeSwap_V3", "Uniswap_V3", "QUOTE_ONLY"):
            self.assertIn(js_tok, js_src)

    def test_verify_profit_and_auto_trader_quote_only_and_min_profit_guards(self):
        """Verify /api/trade/verify-profit skips QUOTE_ONLY V3 routes in LIVE and run_auto_trader_cycle enforces min_profit & QUOTE_ONLY."""
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True
        arbitrage._MARKET_CACHE.clear()

        client, hdrs = self._login_client(self.uid1, "alice_step5")
        client.post("/api/settings", json={
            "chain_id": 42161,
            "trading_mode": "LIVE",
            "emergency_stop": False,
            "auto_trade": True,
            "confirm_live": True,
            "live_trading_armed": True,
            "min_profit": 0.50,
            "symbol": "WETH/USDC",
        }, headers=hdrs)

        v3_and_v2_quotes = {
            "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 2900.0, "base_reserve": 5000.0, "quote_reserve": 14_500_000.0, "fee_pct": 0.05, "is_v3": True, "execution_status": "QUOTE_ONLY", "source": "on-chain-rpc"},
            "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 3000.0, "base_reserve": 5000.0, "quote_reserve": 15_000_000.0, "fee_pct": 0.30, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 3030.0, "base_reserve": 5000.0, "quote_reserve": 15_150_000.0, "fee_pct": 0.30, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
        }

        arb_cfg = config.CHAIN_REGISTRY[42161]
        with patch("dex_engine.get_all_dex_quotes", return_value=v3_and_v2_quotes), \
             patch("dex_engine.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.02, "gas_cost_usd": 0.005, "l2_gas_cost_usd": 0.005, "is_gas_acceptable": True}), \
             patch.dict(os.environ, {"UNISWAP_V3_ADAPTER_ADDRESS": "", "ARB_UNISWAP_V3_ADAPTER": "", "PANCAKESWAP_V3_ADAPTER_ADDRESS": "", "ARB_PANCAKESWAP_V3_ADAPTER": ""}), \
             patch.dict(arb_cfg["v3_protocols"]["Uniswap_V3"], {"adapter_address": ""}), \
             patch.dict(arb_cfg["v3_protocols"]["PancakeSwap_V3"], {"adapter_address": ""}):
            # Explicit QUOTE_ONLY DEX pair is rejected
            r_qo = client.post("/api/trade/verify-profit", json={
                "chain_id": 42161,
                "symbol": "WETH/USDC",
                "buy_dex": "Uniswap_V3",
                "sell_dex": "SushiSwap_V2",
                "trade_amount": 10.0,
            }, headers=hdrs)
            self.assertFalse(r_qo.get_json()["is_profitable"])
            self.assertEqual(r_qo.get_json()["execution_status"], "QUOTE_ONLY")

            # Unconstrained verify-profit skips Uniswap_V3 (QUOTE_ONLY) and selects executable Uniswap_V2 -> SushiSwap_V2
            r_exec = client.post("/api/trade/verify-profit", json={
                "chain_id": 42161,
                "symbol": "WETH/USDC",
                "trade_amount": 20.0,
            }, headers=hdrs)
            j_exec = r_exec.get_json()
            self.assertTrue(j_exec["is_profitable"])
            self.assertEqual(j_exec["buy_dex"], "Uniswap_V2")
            self.assertEqual(j_exec["sell_dex"], "SushiSwap_V2")

        # run_auto_trader_cycle enforces min_profit=$0.50 even when market spread yields +$0.06
        small_profit_mkt = {
            "arbitrage_available": True,
            "is_profitable": True,
            "token_pair": "WETH/USDC",
            "best_route": {
                "buy_dex": "Uniswap_V2",
                "sell_dex": "SushiSwap_V2",
                "token_pair": "WETH/USDC",
                "amount_in": 10.0,
                "net_profit_usdt": 0.06,
                "execution_status": "EXECUTABLE",
            },
            "opportunities": [],
        }
        with patch("app.analyze_market", return_value=small_profit_mkt):
            cyc = app_module.run_auto_trader_cycle()
        self.assertIn((self.uid1, "BELOW_MIN_PROFIT"), cyc["skipped"])

    def test_analyze_market_prioritizes_executable_v2_over_quote_only_v3_and_v3_adapter_deploy(self):
        """Verify analyze_market() selects top EXECUTABLE V2 route over higher-spread QUOTE_ONLY V3 route when
        adapters are unconfigured, keeps QUOTE_ONLY visible in top_opportunities, exposes /api/contract/v3-adapter-artifact,
        and switches to V3 immediately once adapter addresses are persisted via POST /api/settings."""
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True
        arbitrage._MARKET_CACHE.clear()

        def fake_mixed_v3_v2_quotes(amount_usdt, base_sym="WETH", quote_sym="USDT", chain_id=None, trading_mode=None):
            pair = f"{base_sym}/{quote_sym}"
            v3_exec_st = "EXECUTABLE" if (config.is_v3_adapter_configured("Uniswap_V3", 42161) and config.is_v3_adapter_configured("PancakeSwap_V3", 42161)) else "QUOTE_ONLY"
            if pair == "WETH/USDC":
                return {
                    # Higher V3 spread (+2.5%, 0.05% fee)
                    "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 2950.0, "base_reserve": 5000.0, "quote_reserve": 14_750_000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": v3_exec_st, "source": "on-chain-rpc"},
                    "PancakeSwap_V3": {"dex": "PancakeSwap_V3", "spot_price": 3025.0, "base_reserve": 5000.0, "quote_reserve": 15_125_000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": v3_exec_st, "source": "on-chain-rpc"},
                    # Solid V2 spread (+1.0%)
                    "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 2985.0, "base_reserve": 5000.0, "quote_reserve": 14_925_000.0, "fee_pct": 0.30, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                    "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 3015.0, "base_reserve": 5000.0, "quote_reserve": 15_075_000.0, "fee_pct": 0.30, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                }
            return {}

        uni_v3_cfg = config.CHAIN_REGISTRY[42161]["v3_protocols"]["Uniswap_V3"]
        cake_v3_cfg = config.CHAIN_REGISTRY[42161]["v3_protocols"]["PancakeSwap_V3"]
        orig_uni_adapter = uni_v3_cfg.get("adapter_address", "")
        orig_cake_adapter = cake_v3_cfg.get("adapter_address", "")
        orig_uni_router = config.CHAIN_REGISTRY[42161]["routers"]["Uniswap_V3"]
        orig_cake_router = config.CHAIN_REGISTRY[42161]["routers"]["PancakeSwap_V3"]

        try:
            with patch.dict(os.environ, {"UNISWAP_V3_ADAPTER_ADDRESS": "", "PANCAKESWAP_V3_ADAPTER_ADDRESS": ""}):
                uni_v3_cfg["adapter_address"] = ""
                cake_v3_cfg["adapter_address"] = ""

                with patch("arbitrage.get_all_dex_quotes", side_effect=fake_mixed_v3_v2_quotes), \
                     patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.02, "gas_cost_usd": 0.005, "l2_gas_cost_usd": 0.005, "is_gas_acceptable": True}):
                    mkt = arbitrage.analyze_market(custom_amount=10.0, chain_id=42161, trading_mode="LIVE")

                self.assertIsNotNone(mkt)
                # Best route MUST be EXECUTABLE V2, NEVER QUOTE_ONLY V3
                self.assertEqual(mkt["best_route"]["execution_status"], "EXECUTABLE")
                self.assertEqual(mkt["best_route"]["buy_dex"], "Uniswap_V2")
                self.assertEqual(mkt["best_route"]["sell_dex"], "SushiSwap_V2")
                # top_opportunities still displays the QUOTE_ONLY V3 route for price discovery
                top_statuses = {f"{o['buy_dex']}->{o['sell_dex']}": o.get("execution_status") for o in mkt["top_opportunities"]}
                self.assertEqual(top_statuses.get("Uniswap_V3->PancakeSwap_V3"), "QUOTE_ONLY")

                # Verify /api/contract/v3-adapter-artifact returns compiled ABI, bytecode, and Arbitrum constructor presets
                client, hdrs = self._login_client(self.uid1, "alice_step5")
                art_res = client.get("/api/contract/v3-adapter-artifact?chain_id=42161")
                self.assertEqual(art_res.status_code, 200)
                art_json = art_res.get_json()
                self.assertTrue(art_json["success"])
                self.assertEqual(art_json["contractName"], "V3ToV2RouterAdapter")
                self.assertTrue(art_json["bytecode"].startswith("0x"))
                self.assertIsInstance(art_json["abi"], list)
                self.assertEqual(art_json["constructor_presets"]["Uniswap_V3"]["v3Router"], "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45")
                self.assertEqual(art_json["constructor_presets"]["Uniswap_V3"]["quoterV2"], "0x61fFE014bA17989E743c5F6cB21bF9697530B21e")
                self.assertTrue(art_json["constructor_presets"]["Uniswap_V3"]["isSwapRouter02"])
                self.assertEqual(art_json["constructor_presets"]["PancakeSwap_V3"]["v3Router"], "0x1b81D678ffb9C0263b24A97847620C99d213eB14")
                self.assertEqual(art_json["constructor_presets"]["PancakeSwap_V3"]["quoterV2"], "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997")
                self.assertFalse(art_json["constructor_presets"]["PancakeSwap_V3"]["isSwapRouter02"])

                # Persist adapter addresses via POST /api/settings -> is_v3_adapter_configured flips True immediately
                uni_adp = "0x1111111111111111111111111111111111111111"
                cake_adp = "0x2222222222222222222222222222222222222222"
                set_res = client.post("/api/settings", json={
                    "chain_id": 42161,
                    "UNISWAP_V3_ADAPTER_ADDRESS": uni_adp,
                    "PANCAKESWAP_V3_ADAPTER_ADDRESS": cake_adp,
                }, headers=hdrs)
                self.assertEqual(set_res.status_code, 200)
                set_json = set_res.get_json()
                self.assertTrue(set_json["success"])
                self.assertEqual(set_json["settings"]["uniswap_v3_adapter_address"], uni_adp)
                self.assertEqual(set_json["settings"]["pancakeswap_v3_adapter_address"], cake_adp)
                self.assertTrue(config.is_v3_adapter_configured(42161, "Uniswap_V3"))
                self.assertTrue(config.is_v3_adapter_configured(42161, "PancakeSwap_V3"))

                # Re-running analyze_market() now selects the higher-profit EXECUTABLE V3 route
                arbitrage._MARKET_CACHE.clear()
                with patch("arbitrage.get_all_dex_quotes", side_effect=fake_mixed_v3_v2_quotes), \
                     patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.02, "gas_cost_usd": 0.005, "l2_gas_cost_usd": 0.005, "is_gas_acceptable": True}):
                    mkt_after = arbitrage.analyze_market(custom_amount=10.0, chain_id=42161, trading_mode="LIVE")
                self.assertEqual(mkt_after["best_route"]["buy_dex"], "Uniswap_V3")
                self.assertEqual(mkt_after["best_route"]["sell_dex"], "PancakeSwap_V3")
                self.assertEqual(mkt_after["best_route"]["execution_status"], "EXECUTABLE")
        finally:
            uni_v3_cfg["adapter_address"] = orig_uni_adapter
            cake_v3_cfg["adapter_address"] = orig_cake_adapter
            config.CHAIN_REGISTRY[42161]["routers"]["Uniswap_V3"] = orig_uni_router
            config.CHAIN_REGISTRY[42161]["routers"]["PancakeSwap_V3"] = orig_cake_router
            os.environ.pop("UNISWAP_V3_ADAPTER_ADDRESS", None)
            os.environ.pop("PANCAKESWAP_V3_ADAPTER_ADDRESS", None)

        html_src = open(os.path.join(BASE_DIR, "templates", "index.html"), encoding="utf-8").read()
        js_src = open(os.path.join(BASE_DIR, "static", "app.js"), encoding="utf-8").read()
        for el_id in ('id="cfgUniswapV3AdapterAddress"', 'id="cfgPancakeV3AdapterAddress"', 'id="btnDeployUniswapV3Adapter"', 'id="btnDeployPancakeV3Adapter"', 'id="btnExecuteManual"'):
            self.assertIn(el_id, html_src)
        for js_tok in ("deployV3AdapterWithMetaMask", "/api/contract/v3-adapter-artifact", "Deploy V3 Adapter in Settings to execute V3 routes"):
            self.assertIn(js_tok, js_src)

    def test_v3_decimal_tick_sanity_unrealistic_spread_guard_and_pending_sig_dedup(self):
        """Regression test for:
        1) V3 QuoterV2 18-vs-6 decimal scaling and thin-tier (ticks/gas/peg/sqrtPriceX96After) rejection
        2) >5% UNREALISTIC_SPREAD_GUARD on blue-chip pairs in LIVE analyze_market, verify-profit & auto-trader
        3) 60s PENDING_SIGNATURE audit log deduplication per (chain_id, symbol, buy_dex, sell_dex) & Sign UI wiring
        """
        import dex_engine
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True
        dex_engine._PAIR_ADDRESS_CACHE.clear()
        dex_engine._MISSING_PAIR_CACHE.clear()
        arbitrage._MARKET_CACHE.clear()
        app_module.user_execution_audit_logs.clear()
        app_module.clear_user_pending_signature_cache()

        arb = config.CHAIN_REGISTRY[42161]
        weth_addr = arb["tokens"]["WETH"]["address"].lower()
        usdc_addr = arb["tokens"]["USDC"]["address"].lower()
        usdt_addr = arb["tokens"]["USDT"]["address"].lower()

        def _pack_quoter_v2(amount_out: int, sqrt_x96: int, ticks: int, gas: int) -> str:
            return "0x" + "".join(
                hex(int(v))[2:].zfill(64) for v in (amount_out, sqrt_x96, ticks, gas)
            )

        # Compute exact sqrtPriceX96 for ~3000 USDC per 1 WETH (token0=WETH dec=18, token1=USDC dec=6 => price=3000 * 10^(6-18)=3e-9)
        import math
        sqrt_weth_3000 = int(math.sqrt(3000.0 * (10 ** (6 - 18))) * (1 << 96))
        # Healthy 18-vs-6 WETH/USDC on 500 bps tier vs distorted 100 bps tier (9 ticks, 2.9M gas)
        def _fake_quoter_weth_and_stable(to_addr, calldata, block="latest", chain_id=None):
            t_in = "0x" + calldata[10:74][-40:].lower()
            t_out = "0x" + calldata[74:138][-40:].lower()
            amt_in = int(calldata[138:202], 16)
            fee_tier = int(calldata[202:266], 16)
            if t_in == usdc_addr and t_out == weth_addr:
                # Forward $5.00 = 5_000_000 raw (6 decimals) -> ~0.001667 WETH (18 decimals)
                assert amt_in == 5_000_000
                if fee_tier == 100:
                    # Phantom thin tier crossing 9 ticks with 2.9M gas
                    return _pack_quoter_v2(int(0.0063 * 1e18), sqrt_weth_3000 * 2, 9, 2_900_000)
                return _pack_quoter_v2(int((5.0 / 3000.0) * 1e18), sqrt_weth_3000, 1, 95_000)
            if t_in == weth_addr and t_out == usdc_addr:
                # Reverse WETH -> USDC (6 decimals)
                human_weth = amt_in / 1e18
                return _pack_quoter_v2(int(human_weth * 2997.0 * 1e6), sqrt_weth_3000, 1, 95_000)
            if t_in == usdt_addr and t_out == usdc_addr:
                # Distorted 100 bps (5.0 USDT -> 1.31131 USDC = $3.81, 9 ticks, 2.98M gas) vs healthy 500 bps (4.997 USDC)
                sqrt_1to1 = int(math.sqrt(1.0) * (1 << 96))
                if fee_tier == 100:
                    return _pack_quoter_v2(1_311_310, int(sqrt_1to1 * 0.01), 9, 2_986_588)
                if fee_tier == 500:
                    return _pack_quoter_v2(4_997_500, sqrt_1to1, 1, 105_000)
                return "0x"
            if t_in == usdc_addr and t_out == usdt_addr:
                sqrt_1to1 = int(math.sqrt(1.0) * (1 << 96))
                if fee_tier == 500:
                    return _pack_quoter_v2(4_995_000, sqrt_1to1, 1, 105_000)
                return "0x"
            return "0x"

        with patch("dex_engine.eth_call", side_effect=_fake_quoter_weth_and_stable):
            q_weth = dex_engine.fetch_v3_quote("Uniswap_V3", 5.0, "WETH", "USDC", chain_id=42161, trading_mode="LIVE")
            q_stable = dex_engine.fetch_v3_quote("PancakeSwap_V3", 5.0, "USDC", "USDT", chain_id=42161, trading_mode="LIVE")
        # Both must skip thin/distorted 100 bps tier and select healthy 500 bps tier
        self.assertEqual(q_weth["fee_tier_bps"], 500)
        self.assertAlmostEqual(q_weth["spot_price"], 3000.0, delta=15.0)
        self.assertEqual(q_stable["fee_tier_bps"], 500)
        self.assertAlmostEqual(q_stable["spot_price"], 1.0, delta=0.02)

        # 2. Unrealistic >5% spread guard rejects phantom spread in LIVE mode across analyze_market & verify-profit & auto-trader
        phantom_quotes = {
            "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 1.0005, "base_reserve": 8_000_000.0, "quote_reserve": 8_004_000.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            "PancakeSwap_V3": {"dex": "PancakeSwap_V3", "spot_price": 3.8130, "base_reserve": 8_000_000.0, "quote_reserve": 30_504_000.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
        }
        client, hdrs = self._login_client(self.uid1, "alice_step5")
        client.post("/api/settings", json={
            "chain_id": 42161,
            "trading_mode": "LIVE",
            "emergency_stop": False,
            "auto_trade": True,
            "confirm_live": True,
            "live_trading_armed": True,
            "min_profit": 0.01,
            "symbol": "USDC/USDT",
            "pair_mode": "manual",
        }, headers=hdrs)

        arbitrage._MARKET_CACHE.clear()
        with patch("arbitrage.get_all_dex_quotes", return_value=phantom_quotes), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.02, "gas_cost_usd": 0.005, "l2_gas_cost_usd": 0.005, "is_gas_acceptable": True}), \
             patch("config.is_v3_adapter_configured", return_value=True):
            mkt_guard = arbitrage.analyze_market(custom_amount=5.0, chain_id=42161, user_id=self.uid1, symbol="USDC/USDT", trading_mode="LIVE", scan_all_pairs=False)
        self.assertFalse(mkt_guard["is_profitable"])
        self.assertEqual(mkt_guard["best_route"]["profitability_status"], "UNREALISTIC_SPREAD_GUARD")
        self.assertTrue(mkt_guard["best_route"]["unrealistic_spread_guard"])

        with patch("dex_engine.get_all_dex_quotes", return_value=phantom_quotes), \
             patch("dex_engine.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.02, "gas_cost_usd": 0.005, "l2_gas_cost_usd": 0.005, "is_gas_acceptable": True}), \
             patch("config.is_v3_adapter_configured", return_value=True):
            vp_res = client.post("/api/trade/verify-profit", json={
                "chain_id": 42161,
                "symbol": "USDC/USDT",
                "buy_dex": "Uniswap_V3",
                "sell_dex": "PancakeSwap_V3",
                "trade_amount": 5.0,
            }, headers=hdrs)
            vp_json = vp_res.get_json()
        self.assertFalse(vp_json["is_profitable"])
        self.assertIn("UNREALISTIC_SPREAD_GUARD", vp_json["skip_reason"])

        with patch.object(config, "EMERGENCY_STOP", False), \
             patch.object(config, "GLOBAL_AUTO_TRADE_KILLSWITCH", False), \
             patch.object(config, "PRIVATE_KEY", ""), \
             patch("app.get_auto_trade_enabled_users", return_value=[self.uid1]), \
             patch("app.analyze_market", return_value=mkt_guard):
            res_guarded = app_module.run_auto_trader_cycle()
        self.assertIn((self.uid1, "UNREALISTIC_SPREAD_GUARD"), res_guarded["skipped"])
        self.assertEqual(len(app_module.user_execution_audit_logs.get(self.uid1, [])), 0)

        # 3. PENDING_SIGNATURE audit log deduplicates identical (chain_id, symbol, buy_dex, sell_dex) within 60s
        realistic_market = {
            "arbitrage_available": True,
            "is_profitable": True,
            "token_pair": "WETH/USDC",
            "best_route": {
                "chain_id": 42161,
                "token_pair": "WETH/USDC",
                "buy_dex": "Uniswap_V2",
                "sell_dex": "SushiSwap_V2",
                "amount_in": 5.0,
                "net_profit_usdt": 0.045,
                "spread_pct": 1.60,
                "execution_status": "EXECUTABLE",
                "is_profitable": True,
                "unrealistic_spread_guard": False,
                "profitability_status": "PROFITABLE",
            },
            "opportunities": [],
        }
        client.post("/api/settings", json={"symbol": "WETH/USDC", "pair_mode": "manual"}, headers=hdrs)
        with patch.object(config, "EMERGENCY_STOP", False), \
             patch.object(config, "GLOBAL_AUTO_TRADE_KILLSWITCH", False), \
             patch.object(config, "PRIVATE_KEY", ""), \
             patch("app.get_auto_trade_enabled_users", return_value=[self.uid1]), \
             patch("app.analyze_market", return_value=realistic_market):
            r1 = app_module.run_auto_trader_cycle()
            r2 = app_module.run_auto_trader_cycle()
            r3 = app_module.run_auto_trader_cycle()
        self.assertIn((self.uid1, "PENDING_SIGNATURE"), r1["skipped"])
        self.assertIn((self.uid1, "PENDING_SIGNATURE"), r2["skipped"])
        self.assertIn((self.uid1, "PENDING_SIGNATURE"), r3["skipped"])
        pending_entries = [
            ev for ev in app_module.user_execution_audit_logs.get(self.uid1, [])
            if ev.get("event_type") == "PENDING_SIGNATURE"
        ]
        self.assertEqual(len(pending_entries), 1)
        last_res = app_module.user_last_trade_results.get(self.uid1) or {}
        self.assertEqual(last_res.get("buy_dex"), "Uniswap_V2")
        self.assertEqual(last_res.get("sell_dex"), "SushiSwap_V2")
        self.assertEqual(last_res.get("token_pair"), "WETH/USDC")

        # UI MetaMask direct-sign wiring in Diagnostics Banner, Toast, and /trades rows
        html_src = open(os.path.join(BASE_DIR, "templates", "index.html"), encoding="utf-8").read()
        js_src = open(os.path.join(BASE_DIR, "static", "app.js"), encoding="utf-8").read()
        self.assertIn('id="btnDiagSignMetaMask"', html_src)
        for tok in ("signPendingRouteInMetaMask", "signPendingRouteFromEl", "btn-toast-action", "btn-sign-metamask", "Sign in MetaMask"):
            self.assertIn(tok, js_src)

    def test_multicall3_batch_quoting_fast_hot_wallet_and_750ms_ui_scan(self):
        """Regression test for:
        1) Multicall3 aggregate3 encode/decode + single-RPC batch quoting (< 1s) with parallel fallback
        2) analyze_market scan_ms + multicall3_used metrics & /api/market scan_ms payload
        3) Hot-wallet cached nonce/gas/allowance, 0.0015 ETH gas reserve, MAX_TRADE_AMOUNT cap & wait_for_transaction_receipt(timeout=3.0, poll_latency=0.15)
        4) Frontend 750ms polling with in-flight lock & scanLatencyBadge UI wiring
        """
        import math
        import dex_engine
        import live_executor
        from eth_account import Account
        from unittest.mock import MagicMock

        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True
        dex_engine._PAIR_ADDRESS_CACHE.clear()
        dex_engine._MISSING_PAIR_CACHE.clear()
        dex_engine._PAIR_TOKEN0_CACHE.clear()
        arbitrage._MARKET_CACHE.clear()
        live_executor.reset_hot_wallet_caches()

        # 1. Verify Multicall3 ABI roundtrip
        sample_calls = [
            ("0x1111111111111111111111111111111111111111", True, "0x0902f1ac"),
            ("0x2222222222222222222222222222222222222222", True, dex_engine.encode_get_amounts_out(5_000_000, [
                "0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
                "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1",
            ])),
        ]
        cd_mc = dex_engine.encode_multicall3_aggregate3(sample_calls)
        self.assertTrue(cd_mc.startswith("0x82ad56cb"))

        def _encode_mc_results(items):
            # items: list of (bool_ok, bytes_hex)
            n = len(items)
            elems = []
            for ok, bhex in items:
                raw = bhex[2:] if bhex.startswith("0x") else bhex
                if len(raw) % 2:
                    raw = "0" + raw
                blen = len(raw) // 2
                padded = raw.ljust(((len(raw) + 63) // 64) * 64, "0") if raw else ""
                elems.append(
                    dex_engine.pad_uint256(1 if ok else 0)
                    + dex_engine.pad_uint256(64)
                    + dex_engine.pad_uint256(blen)
                    + padded
                )
            offsets = []
            off = n * 32
            for e in elems:
                offsets.append(dex_engine.pad_uint256(off))
                off += len(e) // 2
            return "0x" + dex_engine.pad_uint256(32) + dex_engine.pad_uint256(n) + "".join(offsets) + "".join(elems)

        roundtrip = dex_engine.decode_multicall3_aggregate3(_encode_mc_results([(True, "0xdeadbeef"), (False, "0x")]))
        self.assertEqual(roundtrip, [(True, "0xdeadbeef"), (False, "0x")])

        # 2. Mock Multicall3 eth_call across V2 + V3 for Arbitrum 2-pair scan
        arb = config.CHAIN_REGISTRY[42161]
        weth_addr = arb["tokens"]["WETH"]["address"].lower()
        usdc_addr = arb["tokens"]["USDC"]["address"].lower()
        usdt_addr = arb["tokens"]["USDT"]["address"].lower()

        mc_addr_l = config.MULTICALL3_ADDRESS.lower()
        eth_call_log = []
        uni_pair_weth_usdc = "0xaaa1000000000000000000000000000000000001"
        sushi_pair_weth_usdc = "0xaaa2000000000000000000000000000000000002"
        uni_pair_weth_usdt = "0xbbb1000000000000000000000000000000000001"
        sushi_pair_weth_usdt = "0xbbb2000000000000000000000000000000000002"

        # Warm getPair + token0 via first aggregate3 responses, or pre-answer all inner aggregate3 calls dynamically
        sqrt_weth_3000 = int(math.sqrt(3000.0 * (10 ** (6 - 18))) * (1 << 96))

        def _pack_reserves(r0, r1):
            return "0x" + dex_engine.pad_uint256(r0) + dex_engine.pad_uint256(r1) + dex_engine.pad_uint256(1700000000)

        def _pack_amounts_out(a0, a1):
            return "0x" + dex_engine.pad_uint256(32) + dex_engine.pad_uint256(2) + dex_engine.pad_uint256(a0) + dex_engine.pad_uint256(a1)

        def _pack_quoter(aout, sq, ticks, gas):
            return "0x" + dex_engine.pad_uint256(aout) + dex_engine.pad_uint256(sq) + dex_engine.pad_uint256(ticks) + dex_engine.pad_uint256(gas)

        def _fake_mc_eth_call(to_address, calldata, block="latest", chain_id=None):
            eth_call_log.append(to_address.lower())
            if to_address.lower() != mc_addr_l or not calldata.startswith("0x82ad56cb"):
                return "0x"
            # Unpack inner calls from aggregate3
            body = calldata[10:]
            arr_off = int(body[:64], 16) * 2
            n = int(body[arr_off:arr_off + 64], 16)
            arr_start = arr_off + 64
            replies = []
            for i in range(n):
                rel = int(body[arr_start + i * 64: arr_start + (i + 1) * 64], 16) * 2
                ep = arr_start + rel
                tgt = "0x" + body[ep:ep + 64][-40:].lower()
                b_rel = int(body[ep + 128: ep + 192], 16) * 2
                bp = ep + b_rel
                blen = int(body[bp:bp + 64], 16)
                inner_cd = "0x" + body[bp + 64: bp + 64 + blen * 2]
                sel = inner_cd[:10].lower()

                if sel == "0xe6a43905":  # Factory.getPair
                    if tgt == arb["factories"]["Uniswap_V2"].lower():
                        replies.append((True, "0x" + dex_engine.pad_address(uni_pair_weth_usdt if usdt_addr in inner_cd.lower() else uni_pair_weth_usdc)))
                    elif tgt == arb["factories"]["SushiSwap_V2"].lower():
                        replies.append((True, "0x" + dex_engine.pad_address(sushi_pair_weth_usdt if usdt_addr in inner_cd.lower() else sushi_pair_weth_usdc)))
                    else:
                        replies.append((True, "0x" + dex_engine.pad_uint256(0)))
                elif sel == "0x0dfe1681":  # token0() -> WETH (0x82af < 0xaf88 & 0x82af < 0xfd08)
                    replies.append((True, "0x" + dex_engine.pad_address(weth_addr)))
                elif sel == "0x0902f1ac":  # getReserves()
                    if tgt in (uni_pair_weth_usdc, uni_pair_weth_usdt):
                        replies.append((True, _pack_reserves(int(500 * 1e18), int(1_500_000 * 1e6))))  # 3000.0
                    else:
                        replies.append((True, _pack_reserves(int(500 * 1e18), int(1_521_000 * 1e6))))  # 3042.0 (+1.4%)
                elif sel == "0xd06ca61f":  # getAmountsOut(10e6, [quote, WETH])
                    if tgt == arb["routers"]["Uniswap_V2"].lower():
                        replies.append((True, _pack_amounts_out(10_000_000, int((10.0 / 3009.0) * 1e18))))
                    else:
                        replies.append((True, _pack_amounts_out(10_000_000, int((10.0 / 3051.0) * 1e18))))
                elif sel == "0xc6a5026a":  # QuoterV2.quoteExactInputSingle
                    t_in = "0x" + inner_cd[10:74][-40:].lower()
                    amt_in = int(inner_cd[138:202], 16)
                    if t_in in (usdc_addr, usdt_addr):
                        replies.append((True, _pack_quoter(int((10.0 / 3018.0) * 1e18), sqrt_weth_3000, 1, 95_000)))
                    else:
                        replies.append((True, _pack_quoter(int((amt_in / 1e18) * 3015.0 * 1e6), sqrt_weth_3000, 1, 95_000)))
                else:
                    replies.append((False, "0x"))
            return _encode_mc_results(replies)

        with patch("dex_engine.eth_call", side_effect=_fake_mc_eth_call), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.02, "gas_cost_usd": 0.005, "l2_gas_cost_usd": 0.005, "is_gas_acceptable": True}):
            mkt_mc = arbitrage.analyze_market(
                custom_amount=10.0, chain_id=42161, trading_mode="LIVE", scan_all_pairs=True, pairs=["WETH/USDC", "WETH/USDT"]
            )
        self.assertIsNotNone(mkt_mc)
        self.assertTrue(mkt_mc["multicall3_used"])
        self.assertLess(mkt_mc["scan_ms"], 1000.0)
        self.assertTrue(all(addr == mc_addr_l for addr in eth_call_log))
        self.assertEqual(mkt_mc["best_route"]["buy_dex"], "Uniswap_V2")
        self.assertEqual(mkt_mc["best_route"]["sell_dex"], "SushiSwap_V2")

        # Fallback to parallel worker pool when Multicall3 returns empty
        with patch("dex_engine.eth_call", return_value="0x"):
            fb_res = dex_engine.fetch_all_quotes_multicall3(10.0, "WETH", "USDC", chain_id=42161, trading_mode="LIVE")
        self.assertIsNone(fb_res)

        # 3. Hot-wallet execution caches + 0.0015 ETH gas reserve + MAX_TRADE_AMOUNT + poll_latency=0.15 & timeout=3.0
        test_acct = Account.create()
        mock_w3 = MagicMock()
        mock_w3.eth.chain_id = 42161
        mock_w3.eth.get_balance.return_value = int(0.01 * 1e18)
        mock_w3.eth.get_transaction_count.return_value = 7
        mock_w3.eth.get_block.return_value = {"baseFeePerGas": 100_000_000}
        mock_w3.eth.max_priority_fee = 10_000_000
        mock_w3.eth.send_raw_transaction.return_value = b"\xab" * 32
        receipt_dict = {"status": 1, "blockNumber": 123456, "gasUsed": 210_000, "effectiveGasPrice": 110_000_000}
        mock_w3.eth.wait_for_transaction_receipt.return_value = receipt_dict

        mock_contract = MagicMock()
        mock_contract.functions.balanceOf.side_effect = lambda holder_addr: MagicMock(
            call=MagicMock(return_value=int(100 * 1e6) if str(holder_addr).lower() == test_acct.address.lower() else 0)
        )
        mock_contract.functions.allowance.return_value.call.return_value = int(500 * 1e6)
        mock_contract.functions.simulateArbitrage.return_value.call.return_value = (True, int(0.15 * 1e6), int(0.002 * 1e18), int(5.15 * 1e6))
        mock_contract.functions.executeArbitrage.return_value.estimate_gas.return_value = 210_000
        mock_contract.functions.executeArbitrage.return_value.build_transaction.side_effect = lambda tx_p: {
            "to": "0x" + "1" * 40, "value": 0, "data": b"", "nonce": tx_p["nonce"],
            "gas": tx_p["gas"], "maxFeePerGas": tx_p["maxFeePerGas"], "maxPriorityFeePerGas": tx_p["maxPriorityFeePerGas"], "chainId": 42161,
        }
        mock_ev_inst = MagicMock()
        mock_ev_inst.process_receipt.return_value = [{"args": {"netProfit": int(0.12 * 1e6)}}]
        mock_contract.events.ArbitrageExecuted.return_value = mock_ev_inst
        mock_w3.eth.contract.return_value = mock_contract

        hot_plan = {
            "user_id": 0,
            "chain_id": 42161,
            "buy_dex": "Uniswap_V2",
            "sell_dex": "SushiSwap_V2",
            "token_pair": "WETH/USDC",
            "amount_in": 5.0,
            "buy_price": 3000.0,
            "eth_price_usdt": 3000.0,
            "gas_cost_usdt": 0.005,
            "trading_mode": "LIVE",
            "live_trading_armed": True,
            "contract_address": "0x" + "9" * 40,
        }
        with patch("live_executor.get_w3", return_value=mock_w3), \
             patch.object(config, "EMERGENCY_STOP", False), \
             patch.object(config, "LIVE_TRADING_ARMED", True), \
             patch.object(config, "TRADING_MODE", "LIVE"), \
             patch.object(config, "PRIVATE_KEY", test_acct.key.hex()), \
             patch.object(config, "WALLET_ADDRESS", ""), \
             patch("arbitrage.daily_loss_limit_reached", return_value=False):
            r_exec1 = live_executor.execute_live(hot_plan)
            self.assertTrue(r_exec1["success"])
            mock_w3.eth.wait_for_transaction_receipt.assert_called_once()
            _, wk = mock_w3.eth.wait_for_transaction_receipt.call_args
            self.assertEqual(wk["timeout"], 3.0)
            self.assertEqual(wk["poll_latency"], 0.15)
            self.assertEqual(mock_w3.eth.get_transaction_count.call_count, 1)
            self.assertEqual(mock_contract.functions.allowance.call_count, 1)

            # Second consecutive run uses cached nonce (+1), cached gas fees, and cached allowance!
            r_exec2 = live_executor.execute_live(hot_plan)
            self.assertTrue(r_exec2["success"])
            self.assertEqual(mock_w3.eth.get_transaction_count.call_count, 1)
            self.assertEqual(mock_w3.eth.get_block.call_count, 1)
            self.assertEqual(mock_contract.functions.allowance.call_count, 1)

            # Verify 0.0015 ETH minimum gas reserve enforcement
            mock_w3.eth.get_balance.return_value = int(0.0005 * 1e18)
            r_low_gas = live_executor.execute_live({**hot_plan, "amount_in": 5.0})
            self.assertFalse(r_low_gas["success"])
            self.assertEqual(r_low_gas["status"], "INSUFFICIENT_GAS_BALANCE")

            # Verify strict MAX_TRADE_AMOUNT cap enforcement
            mock_w3.eth.get_balance.return_value = int(0.1 * 1e18)
            r_cap = live_executor.execute_live({**hot_plan, "amount_in": 50.0})
            self.assertFalse(r_cap["success"])
            self.assertEqual(r_cap["status"], "TRADE_SIZE_EXCEEDED")

        # 4. Frontend 750ms polling & scanLatencyBadge wiring
        html_src = open(os.path.join(BASE_DIR, "templates", "index.html"), encoding="utf-8").read()
        js_src = open(os.path.join(BASE_DIR, "static", "app.js"), encoding="utf-8").read()
        self.assertIn('id="scanLatencyBadge"', html_src)
        self.assertIn("MARKET_POLL_INTERVAL_MS = 750", js_src)
        self.assertIn("!isFetchingMarket", js_src)
        self.assertIn("json.scan_ms", js_src)

    def test_max_gas_price_ceiling_persists_db_runtime_and_low_arbitrum_values(self):
        """Verify max_gas_price_gwei persists to DB/runtime config, survives reload, and accepts 0.5 / 2 Gwei."""
        prev_gas_cfg = getattr(config, "MAX_GAS_PRICE_GWEI", 50.0)
        prev_gas_env = os.environ.get("MAX_GAS_PRICE_GWEI")
        try:
            client, hdrs = self._login_client(self.uid1, "alice_step5")

            # 1. Fractional Arbitrum One ceiling (0.5 Gwei) persists across POST -> GET & DB & runtime config
            r1 = client.post("/api/settings", json={"chain_id": 42161, "max_gas_price_gwei": 0.5}, headers=hdrs)
            self.assertEqual(r1.status_code, 200)
            d1 = r1.get_json()
            self.assertTrue(d1["success"])
            self.assertAlmostEqual(float(d1["settings"]["max_gas_price_gwei"]), 0.5, places=4)
            self.assertAlmostEqual(float(config.MAX_GAS_PRICE_GWEI), 0.5, places=4)
            self.assertAlmostEqual(float(database.load_all_bot_settings(user_id=self.uid1)["max_gas_price_gwei"]), 0.5, places=4)

            # Simulate fresh GET /api/settings reload even if global fallback returns to 50.0
            config.MAX_GAS_PRICE_GWEI = 50.0
            g1 = client.get("/api/settings")
            self.assertEqual(g1.status_code, 200)
            self.assertAlmostEqual(float(g1.get_json()["settings"]["max_gas_price_gwei"]), 0.5, places=4)

            # 2. Integer L2 ceiling (2 Gwei) also saves & reloads cleanly
            r2 = client.post("/api/settings", json={"max_gas_price_gwei": 2}, headers=hdrs)
            self.assertEqual(r2.status_code, 200)
            self.assertAlmostEqual(float(r2.get_json()["settings"]["max_gas_price_gwei"]), 2.0, places=4)
            self.assertAlmostEqual(float(config.MAX_GAS_PRICE_GWEI), 2.0, places=4)
            g2 = client.get("/api/settings")
            self.assertAlmostEqual(float(g2.get_json()["settings"]["max_gas_price_gwei"]), 2.0, places=4)

            # 3. Non-positive or malformed values return 400 and leave saved 2.0 untouched
            bad = client.post("/api/settings", json={"max_gas_price_gwei": 0}, headers=hdrs)
            self.assertEqual(bad.status_code, 400)
            bad_str = client.post("/api/settings", json={"max_gas_price_gwei": "invalid"}, headers=hdrs)
            self.assertEqual(bad_str.status_code, 400)
            self.assertAlmostEqual(float(client.get("/api/settings").get_json()["settings"]["max_gas_price_gwei"]), 2.0, places=4)

            # 4. Runtime profit calculation honors 0.5 Gwei ceiling (0.1 Gwei ok, 1.5 Gwei rejected)
            buy_q = {"dex": "Uniswap_V3", "spot_price": 3000.0, "base_reserve": 5000.0, "quote_reserve": 15_000_000.0, "fee_pct": 0.01}
            sell_q = {"dex": "PancakeSwap_V3", "spot_price": 3020.0, "base_reserve": 5000.0, "quote_reserve": 15_100_000.0, "fee_pct": 0.05}
            with patch("arbitrage.config.CHAIN_ID", 42161), patch("arbitrage.config.TRADING_MODE", "MOCK"):
                ok_res = arbitrage._calculate_net_profit(100.0, buy_q, sell_q, gas_price_gwei=0.1, eth_price_usdt=3000.0, max_gas_price_gwei=0.5)
                blocked_res = arbitrage._calculate_net_profit(100.0, buy_q, sell_q, gas_price_gwei=1.5, eth_price_usdt=3000.0, max_gas_price_gwei=0.5)
            self.assertTrue(ok_res["is_gas_acceptable"])
            self.assertFalse(blocked_res["is_gas_acceptable"])

            # 5. UI input supports decimal Gwei (e.g. 0.5) and JS validates before posting
            html_src = open(os.path.join(BASE_DIR, "templates", "index.html"), encoding="utf-8").read()
            js_src = open(os.path.join(BASE_DIR, "static", "app.js"), encoding="utf-8").read()
            self.assertIn('id="cfgGasCeiling" class="form-control" step="0.01" min="0.01"', html_src)
            self.assertIn("max_gas_price_gwei: gasCeilingVal", js_src)
        finally:
            config.MAX_GAS_PRICE_GWEI = prev_gas_cfg
            if prev_gas_env is None:
                os.environ.pop("MAX_GAS_PRICE_GWEI", None)
            else:
                os.environ["MAX_GAS_PRICE_GWEI"] = prev_gas_env

    def test_arbitrum_volatile_pairs_camelot_v3_high_fee_v2_filter_and_gas_buffer(self):
        """Verify ARB/USDC, GMX/USDC, PENDLE/USDC, Camelot V3 Algebra quoter, >1.20% high-fee V2 gate,
        1.15x live Arbitrum gas buffer (~$0.010-$0.015), and STANDBY fail-closed net profit >= 0.005 USDT."""
        import dex_engine
        import app as app_module

        arb = config.CHAIN_REGISTRY[42161]
        for pair in ("WETH/USDC", "WETH/USDT", "USDC/USDT", "ARB/USDC", "GMX/USDC", "PENDLE/USDC"):
            self.assertIn(pair, arb["supported_pairs"])
            self.assertIn(pair, config.PAIRS)
        self.assertEqual(arb["tokens"]["USDC"]["address"], "0xaf88d065e77c8cC2239327C5EDb3A432268e5831")
        self.assertEqual(arb["tokens"]["ARB"]["address"], "0x912CE59144191C1204E64559FE8253a0e49E6548")
        self.assertEqual(arb["tokens"]["GMX"]["address"], "0xfc5A1A6EB076a2C7aD06eD22C90d7E710E35ad0a")
        self.assertEqual(arb["tokens"]["PENDLE"]["address"], "0x0c880f6761F1af8d9Aa9C466984b80DAb9a8c9e8")

        # Camelot V3 Algebra registration & Quoter encode/decode
        self.assertIn("Camelot_V3", arb["dexes"])
        self.assertEqual(arb["factories"]["Camelot_V3"], "0x1a3c9B1D2F0529D97f2AfC5136Cc23e58f1FD35B")
        cam_cfg = arb["v3_protocols"]["Camelot_V3"]
        self.assertEqual(cam_cfg["protocol_type"], "algebra")
        self.assertEqual(cam_cfg["swap_router"], "0x1F721E2E82F6676fce4eA07A5958cF098D339e18")
        self.assertEqual(cam_cfg["quoter_v2"], "0x0Fc73040b26E9bC8514fA028D998E73A254Fa76E")

        dex_engine._MISSING_PAIR_CACHE.clear()
        def fake_camelot_call(to_address, calldata, block="latest", chain_id=None):
            if to_address.lower() == "0x0fc73040b26e9bc8514fa028d998e73a254fa76e" and calldata.startswith("0x2d9ebd1d"):
                tok_in = ("0x" + calldata[10:74][-40:]).lower()
                if tok_in == arb["tokens"]["USDC"]["address"].lower():
                    return "0x" + hex(int(11.8 * 1e18))[2:].zfill(64) + hex(100)[2:].zfill(64)
                return "0x" + hex(int(9.99 * 1e6))[2:].zfill(64) + hex(100)[2:].zfill(64)
            return "0x"

        with patch("dex_engine.eth_call", side_effect=fake_camelot_call):
            q_cam = dex_engine.fetch_v3_quote("Camelot_V3", 10.0, "ARB", "USDC", chain_id=42161, trading_mode="LIVE")
        self.assertEqual(q_cam["dex"], "Camelot_V3")
        self.assertEqual(q_cam["fee_tier_bps"], 100)
        self.assertAlmostEqual(q_cam["fee_pct"], 0.01, places=4)
        self.assertAlmostEqual(q_cam["spot_price"], 10.0 / 11.8, delta=0.02)

        # Arbitrum 1.15x buffer on live eth_gasPrice (~0.02 Gwei -> 0.023 Gwei => ~$0.0125 total swap cost)
        dex_engine._gas_cache_by_chain.pop(42161, None)
        with patch("dex_engine.rpc_call", return_value="0x1312d00"):  # 20,000,000 wei = 0.0200 Gwei
            wei_b, gwei_b = dex_engine.get_gas_price(chain_id=42161)
            self.assertEqual(wei_b, 23_000_000)
            self.assertAlmostEqual(gwei_b, 0.023, places=4)
            g_info = dex_engine.estimate_arbitrage_gas_cost_usd(2100.0, chain_id=42161, include_l1=True)
        # 250k * 0.023e9 / 1e18 * 2100 = $0.012075 L2 + $0.001 L1 = ~$0.0131
        self.assertGreaterEqual(g_info["total_gas_cost_usd"], 0.010)
        self.assertLessEqual(g_info["total_gas_cost_usd"], 0.016)

        # High-fee V2 pools skipped unless cross-DEX spread > 1.20%, while low-fee V3 $5 trade is positive net!
        arbitrage._MARKET_CACHE.clear()
        mixed_quotes = {
            "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 0.9960, "base_reserve": 8_000_000.0, "quote_reserve": 7_968_000.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            "Camelot_V3": {"dex": "Camelot_V3", "spot_price": 1.0015, "base_reserve": 8_000_000.0, "quote_reserve": 8_012_000.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            "ZyberSwap_V2": {"dex": "ZyberSwap_V2", "spot_price": 0.9940, "base_reserve": 500_000.0, "quote_reserve": 497_000.0, "fee_pct": 0.30, "fee_tier_bps": 3000, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            "DeltaSwap_V2": {"dex": "DeltaSwap_V2", "spot_price": 1.0040, "base_reserve": 500_000.0, "quote_reserve": 502_000.0, "fee_pct": 0.30, "fee_tier_bps": 3000, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            "Arbswap_V2": {"dex": "Arbswap_V2", "spot_price": 0.9950, "base_reserve": 500_000.0, "quote_reserve": 497_500.0, "fee_pct": 0.30, "fee_tier_bps": 3000, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            "Swapr_V2": {"dex": "Swapr_V2", "spot_price": 1.0050, "base_reserve": 500_000.0, "quote_reserve": 502_500.0, "fee_pct": 0.30, "fee_tier_bps": 3000, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
        }
        with patch("arbitrage.get_all_dex_quotes", return_value=mixed_quotes), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.023, "gas_cost_usd": 0.0121, "l2_gas_cost_usd": 0.0121, "l1_fee_usd": 0.001, "is_gas_acceptable": True}), \
             patch("config.is_v3_adapter_configured", return_value=True):
            mkt_5 = arbitrage.analyze_market(custom_amount=5.0, chain_id=42161, symbol="USDC/USDT", trading_mode="LIVE", scan_all_pairs=False)

        self.assertTrue(mkt_5["is_profitable"])
        self.assertGreaterEqual(mkt_5["net_profit"], 0.005)
        self.assertEqual(mkt_5["buy_dex"], "Uniswap_V3")
        self.assertEqual(mkt_5["sell_dex"], "Camelot_V3")
        for opp in mkt_5["opportunities"]:
            if opp["buy_dex"] in config.HIGH_FEE_V2_DEXES or opp["sell_dex"] in config.HIGH_FEE_V2_DEXES:
                self.assertGreater(opp["spread_pct"], 1.20)
        # Verify >1.20% high-fee V2 cross-DEX spread IS included when above 1.20%
        self.assertTrue(arbitrage.should_skip_high_fee_v2_route("ZyberSwap_V2", "Swapr_V2", 1.15))
        self.assertFalse(arbitrage.should_skip_high_fee_v2_route("ZyberSwap_V2", "Swapr_V2", 1.35))

        # Fail-closed: STANDBY persists when net profit < 0.005 USDT in LIVE auto-trade cycle
        client, hdrs = self._login_client(self.uid1, "alice_step5")
        client.post("/api/settings", json={
            "chain_id": 42161, "trading_mode": "LIVE", "emergency_stop": False,
            "auto_trade": True, "confirm_live": True, "live_trading_armed": True, "min_profit": 0.005,
        }, headers=hdrs)
        sub_threshold_mkt = {
            "arbitrage_available": True, "is_profitable": True, "token_pair": "ARB/USDC",
            "best_route": {"buy_dex": "Uniswap_V3", "sell_dex": "Camelot_V3", "token_pair": "ARB/USDC", "amount_in": 5.0, "net_profit_usdt": 0.004, "execution_status": "EXECUTABLE"},
            "opportunities": [],
        }
        with patch.object(config, "EMERGENCY_STOP", False), \
             patch.object(config, "GLOBAL_AUTO_TRADE_KILLSWITCH", False), \
             patch("app.get_auto_trade_enabled_users", return_value=[self.uid1]), \
             patch("app.analyze_market", return_value=sub_threshold_mkt):
            cyc = app_module.run_auto_trader_cycle()
        self.assertIn((self.uid1, "BELOW_MIN_PROFIT"), cyc["skipped"])

        html_src = open(os.path.join(BASE_DIR, "templates", "index.html"), encoding="utf-8").read()
        for pair in ("ARB/USDC", "GMX/USDC", "PENDLE/USDC"):
            self.assertIn(f'<option value="{pair}">{pair}</option>', html_src)

    def test_heatmap_and_arbitrage_execution_plan_unified_quote_and_route_sync(self):
        """Verify Heatmap and /arbitrage Execution Plan share unified /api/arbitrage/quote math, dynamic V3 fee labels,
        exact active pair + Buy DEX -> Sell DEX synchronization, and SQLite + localStorage + URL persistence."""
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True
        arbitrage._MARKET_CACHE.clear()

        def fake_arb_quotes(amount_usdt, base_sym="WETH", quote_sym="USDT", chain_id=None, trading_mode=None):
            pair = f"{base_sym}/{quote_sym}"
            if pair == "ARB/USDC":
                return {
                    "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 0.8500, "base_reserve": 500_000.0, "quote_reserve": 425_000.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                    "Camelot_V3": {"dex": "Camelot_V3", "spot_price": 0.8560, "base_reserve": 500_000.0, "quote_reserve": 428_000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                    "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 0.8520, "base_reserve": 200_000.0, "quote_reserve": 170_400.0, "fee_pct": 0.30, "fee_tier_bps": 3000, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                }
            return {
                "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 2100.0, "base_reserve": 5000.0, "quote_reserve": 10_500_000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                "PancakeSwap_V3": {"dex": "PancakeSwap_V3", "spot_price": 2104.0, "base_reserve": 5000.0, "quote_reserve": 10_520_000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            }

        client, hdrs = self._login_client(self.uid1, "alice_step5")
        client.post("/api/settings", json={
            "chain_id": 42161,
            "trading_mode": "LIVE",
            "trade_amount": 5.0,
            "slippage_pct": 0.25,
        }, headers=hdrs)
        client.post("/api/auto-trade", json={"enabled": True}, headers=hdrs)

        # Simulate clicking ARB/USDC heatmap card -> passes exact pair & Buy DEX -> Sell DEX route
        sw = client.post("/api/pair/switch", json={
            "symbol": "ARB/USDC",
            "pair_mode": "manual",
            "chain_id": 42161,
            "buy_dex": "Uniswap_V3",
            "sell_dex": "Camelot_V3",
        }, headers=hdrs)
        self.assertEqual(sw.status_code, 200)
        sw_j = sw.get_json()
        self.assertEqual(sw_j["preferred_buy_dex"], "Uniswap_V3")
        self.assertEqual(sw_j["preferred_sell_dex"], "Camelot_V3")

        with patch("arbitrage.get_all_dex_quotes", side_effect=fake_arb_quotes), \
             patch("dex_engine.get_all_dex_quotes", side_effect=fake_arb_quotes), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.023, "gas_cost_usd": 0.012, "l2_gas_cost_usd": 0.012, "l1_fee_usd": 0.001, "is_gas_acceptable": True}), \
             patch("config.is_v3_adapter_configured", return_value=True):
            # All 3 endpoints return identical pair, route, trade size ($5.00), V3 fees (0.01%/0.05%), and net profit
            ap_j = client.get("/api/market/all-pairs?chain_id=42161&trade_amount=5").get_json()
            q_j = client.get("/api/arbitrage/quote?chain_id=42161").get_json()
            q_alias = client.get("/api/quote?chain_id=42161").get_json()
            mkt_j = client.get("/api/market?chain_id=42161&symbol=ARB/USDC").get_json()

        arb_card = next(p for p in ap_j["pairs"] if p["pair"] == "ARB/USDC")
        self.assertTrue(arb_card["is_active"])
        self.assertEqual(arb_card["trade_amount"], 5.0)
        self.assertEqual(arb_card["buy_dex"], "Uniswap_V3")
        self.assertEqual(arb_card["sell_dex"], "Camelot_V3")
        self.assertAlmostEqual(arb_card["buy_fee_pct"], 0.01, places=4)
        self.assertAlmostEqual(arb_card["sell_fee_pct"], 0.05, places=4)

        self.assertTrue(q_j["success"])
        self.assertTrue(q_alias["success"])
        self.assertEqual(q_j["symbol"], "ARB/USDC")
        self.assertEqual(q_j["buy_dex"], "Uniswap_V3")
        self.assertEqual(q_j["sell_dex"], "Camelot_V3")
        self.assertEqual(q_j["trade_amount"], 5.0)
        self.assertAlmostEqual(q_j["buy_fee_pct"], 0.01, places=4)
        self.assertAlmostEqual(q_j["sell_fee_pct"], 0.05, places=4)
        self.assertAlmostEqual(q_j["net_profit_usdt"], arb_card["net_profit_usdt"], places=4)
        self.assertAlmostEqual(q_j["net_profit_usdt"], mkt_j["data"]["best_route"]["net_profit_usdt"], places=4)
        self.assertEqual(mkt_j["data"]["best_route"]["buy_dex"], "Uniswap_V3")
        self.assertEqual(mkt_j["data"]["best_route"]["sell_dex"], "Camelot_V3")

        # Refresh settings check: pair, route, trade_amount, slippage_pct, and auto_trade persist in SQLite
        s_after = client.get("/api/settings").get_json()["settings"]
        self.assertEqual(s_after["symbol"], "ARB/USDC")
        self.assertEqual(s_after["preferred_buy_dex"], "Uniswap_V3")
        self.assertEqual(s_after["preferred_sell_dex"], "Camelot_V3")
        self.assertAlmostEqual(float(s_after["trade_amount"]), 5.0, places=4)
        self.assertAlmostEqual(float(s_after["slippage_pct"]), 0.25, places=4)
        self.assertTrue(s_after["auto_trade"])

        # Frontend wiring checks (no invalidateAndResetChainUI on DOMContentLoaded, unified quote, localStorage & URL sync)
        html_src = open(os.path.join(BASE_DIR, "templates", "index.html"), encoding="utf-8").read()
        js_src = open(os.path.join(BASE_DIR, "static", "app.js"), encoding="utf-8").read()
        self.assertIn('id="arbDexFeesLabel"', html_src)
        for tok in (
            "/api/arbitrage/quote",
            "fetchUnifiedArbitrageQuote",
            "formatDexProtocolFeesLabel",
            "restoreRouteAndConfigFromUrlAndStorage",
            "persistSelectedRouteToStorage",
            "syncUrlWithActiveRoute",
            "openPairInArbitrageTab",
            "userSelectedRoute",
            "userSlippagePct",
            "userAutoTrade",
        ):
            self.assertIn(tok, js_src)

    def test_auto_best_pair_ranks_strictly_by_net_profit_usd_and_auto_switches(self):
        """Verify Auto-Best Pair ranks strictly by USD net profit (after V3/V2 fees & gas, not raw spread %),
        automatically switches ACTIVE PAIR + Buy DEX -> Sell DEX when another pair wins, and syncs /arbitrage."""
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.AUTO_TRADE_ENABLED = False
        config.EMERGENCY_STOP = True
        arbitrage._MARKET_CACHE.clear()

        phase = {"step": 1}

        def fake_dynamic_quotes(amount_usdt, base_sym="WETH", quote_sym="USDT", chain_id=None, trading_mode=None):
            pair = f"{base_sym}/{quote_sym}"
            # Phase 1: WETH/USDC has HIGHER raw spread (0.90% V2->V2, 0.60% total fee) than ARB/USDC (0.70% V3->V3, 0.06% total fee).
            # Strict USD net profit ranking MUST choose ARB/USDC!
            if pair == "WETH/USDC":
                return {
                    "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 2000.0, "base_reserve": 5000.0, "quote_reserve": 10_000_000.0, "fee_pct": 0.30, "fee_tier_bps": 3000, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                    "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 2018.0, "base_reserve": 5000.0, "quote_reserve": 10_090_000.0, "fee_pct": 0.30, "fee_tier_bps": 3000, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                }
            if pair == "ARB/USDC":
                return {
                    "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 0.8500, "base_reserve": 500_000.0, "quote_reserve": 425_000.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                    "Camelot_V3": {"dex": "Camelot_V3", "spot_price": 0.8560, "base_reserve": 500_000.0, "quote_reserve": 428_000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                }
            if pair == "GMX/USDC" and phase["step"] == 2:
                # Phase 2: GMX/USDC surpasses ARB/USDC in Net Profit USD -> Auto-Best MUST switch ACTIVE PAIR!
                return {
                    "PancakeSwap_V3": {"dex": "PancakeSwap_V3", "spot_price": 28.00, "base_reserve": 50_000.0, "quote_reserve": 1_400_000.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                    "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 28.42, "base_reserve": 50_000.0, "quote_reserve": 1_421_000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                }
            return {
                "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 1.0000, "base_reserve": 10_000_000.0, "quote_reserve": 10_000_000.0, "fee_pct": 0.30, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 1.0010, "base_reserve": 10_000_000.0, "quote_reserve": 10_010_000.0, "fee_pct": 0.30, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            }

        client, hdrs = self._login_client(self.uid1, "alice_step5")
        client.post("/api/settings", json={"chain_id": 42161, "trading_mode": "LIVE", "trade_amount": 5.0}, headers=hdrs)
        client.post("/api/pair/switch", json={"symbol": "AUTO", "chain_id": 42161}, headers=hdrs)

        with patch("arbitrage.get_all_dex_quotes", side_effect=fake_dynamic_quotes), \
             patch("dex_engine.get_all_dex_quotes", side_effect=fake_dynamic_quotes), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.023, "gas_cost_usd": 0.012, "l2_gas_cost_usd": 0.012, "l1_fee_usd": 0.001, "is_gas_acceptable": True}), \
             patch("config.is_v3_adapter_configured", return_value=True):
            # Phase 1: Lower-spread (0.70%) V3 ARB/USDC beats higher-spread (0.90%) V2 WETH/USDC on Net Profit USD!
            mkt1 = client.get("/api/market?chain_id=42161&symbol=AUTO").get_json()
            ap1 = client.get("/api/market/all-pairs?chain_id=42161&trade_amount=5").get_json()
            q1 = client.get("/api/arbitrage/quote?chain_id=42161&symbol=AUTO").get_json()

            self.assertEqual(mkt1["pair_mode"], "auto")
            self.assertEqual(mkt1["symbol"], "ARB/USDC")
            self.assertEqual(mkt1["data"]["best_route"]["buy_dex"], "Uniswap_V3")
            self.assertEqual(mkt1["data"]["best_route"]["sell_dex"], "Camelot_V3")
            self.assertEqual(ap1["active_symbol"], "ARB/USDC")
            self.assertEqual(ap1["best_pair"]["pair"], "ARB/USDC")
            self.assertEqual(q1["symbol"], "ARB/USDC")
            self.assertEqual(q1["buy_dex"], "Uniswap_V3")
            self.assertEqual(q1["sell_dex"], "Camelot_V3")
            weth_card = next(p for p in ap1["pairs"] if p["pair"] == "WETH/USDC")
            arb_card = next(p for p in ap1["pairs"] if p["pair"] == "ARB/USDC")
            self.assertGreater(weth_card["spread_pct"], arb_card["spread_pct"])
            self.assertGreater(arb_card["net_profit_usdt"], weth_card["net_profit_usdt"])

            # Phase 2: Another pair (GMX/USDC) surpasses ARB/USDC -> Auto-Best auto-switches ACTIVE PAIR & route!
            phase["step"] = 2
            arbitrage._MARKET_CACHE.clear()
            mkt2 = client.get("/api/market?chain_id=42161&symbol=AUTO").get_json()
            ap2 = client.get("/api/market/all-pairs?chain_id=42161&trade_amount=5").get_json()
            q2 = client.get("/api/arbitrage/quote?chain_id=42161&symbol=AUTO").get_json()
            s2 = client.get("/api/settings").get_json()["settings"]

            self.assertEqual(mkt2["symbol"], "GMX/USDC")
            self.assertEqual(mkt2["data"]["best_route"]["buy_dex"], "PancakeSwap_V3")
            self.assertEqual(mkt2["data"]["best_route"]["sell_dex"], "Uniswap_V3")
            self.assertEqual(ap2["active_symbol"], "GMX/USDC")
            self.assertEqual(ap2["best_buy_dex"], "PancakeSwap_V3")
            self.assertEqual(ap2["best_sell_dex"], "Uniswap_V3")
            self.assertEqual(q2["symbol"], "GMX/USDC")
            self.assertEqual(q2["buy_dex"], "PancakeSwap_V3")
            self.assertEqual(q2["sell_dex"], "Uniswap_V3")
            self.assertEqual(s2["pair_mode"], "auto")
            self.assertEqual(s2["symbol"], "GMX/USDC")


    def test_v3_liquidity_fee_cap_pendle_usdc_sanity_and_auto_best_executable_fallback(self):
        """V3 pools with liquidity()==0, fee>3000bps, or reverted reverse quotes are rejected; PENDLE/USDC +865% triggers guard; Auto-Best selects valid EXECUTABLE pairs."""
        import dex_engine
        import arbitrage

        arb = config.CHAIN_REGISTRY[42161]
        pendle_addr = arb["tokens"]["PENDLE"]["address"].lower()
        usdc_addr = arb["tokens"]["USDC"]["address"].lower()
        cam_pool = "0x" + "b5" * 20
        uni_pool = "0x" + "c6" * 20
        cam_factory = arb["v3_protocols"]["Camelot_V3"]["factory"].lower()
        uni_factory = arb["v3_protocols"]["Uniswap_V3"]["factory"].lower()
        cam_quoter = arb["v3_protocols"]["Camelot_V3"]["quoter_v2"].lower()
        uni_quoter = arb["v3_protocols"]["Uniswap_V3"]["quoter_v2"].lower()

        dex_engine._MISSING_PAIR_CACHE.clear()
        dex_engine._V3_POOL_ADDR_CACHE.clear()

        def _pad_addr(a: str) -> str:
            return "0x" + a.lower().replace("0x", "").zfill(64)

        def _fake_pendle_eth_call(to_addr, calldata, block="latest", chain_id=None):
            t = str(to_addr or "").lower()
            cd = str(calldata or "").lower()
            if t == cam_factory and cd.startswith(dex_engine.SELECTOR_ALGEBRA_POOL_BY_PAIR):
                return _pad_addr(cam_pool)
            if t == uni_factory and cd.startswith(dex_engine.SELECTOR_V3_GET_POOL):
                fee_hex = int(cd[-64:], 16)
                return _pad_addr(uni_pool) if fee_hex == 3000 else ("0x" + "0" * 64)
            if t == cam_pool and cd.startswith(dex_engine.SELECTOR_V3_POOL_LIQUIDITY):
                # Reproduces live Arbitrum zero-liquidity Camelot PENDLE/USDC pool
                return "0x" + "0" * 64
            if t == uni_pool and cd.startswith(dex_engine.SELECTOR_V3_POOL_LIQUIDITY):
                return "0x" + hex(36_007_192_078_600_136)[2:].zfill(64)
            if t == cam_quoter:
                # Even if Camelot quoter were reached, 1.5% (15000 bps) + empty reverse quote must fail
                tok_in = "0x" + cd[10:74][-40:]
                if tok_in == usdc_addr:
                    return "0x" + hex(int(0.5512 * 1e18))[2:].zfill(64) + hex(15000)[2:].zfill(64)
                return "0x"
            if t == uni_quoter:
                import math
                # PENDLE (0x0c88..., 18 dec) < USDC (0xaf88..., 6 dec) => price = 0.908 USDC/PENDLE
                sqrt_pendle = int(math.sqrt(0.908 * (10 ** (6 - 18))) * (1 << 96))
                tok_in = "0x" + cd[10:74][-40:]
                if tok_in == usdc_addr:
                    return "0x" + hex(int((5.0 / 0.908) * 1e18))[2:].zfill(64) + hex(sqrt_pendle)[2:].zfill(64) + hex(1)[2:].zfill(64) + hex(110_000)[2:].zfill(64)
                return "0x" + hex(int(4.97 * 1e6))[2:].zfill(64) + hex(sqrt_pendle)[2:].zfill(64) + hex(1)[2:].zfill(64) + hex(110_000)[2:].zfill(64)
            return "0x"

        # 1. Camelot V3 zero-liquidity / 15000 bps / empty-reverse pool is rejected, while Uniswap V3 succeeds
        with patch("dex_engine.eth_call", side_effect=_fake_pendle_eth_call):
            with self.assertRaises(RuntimeError):
                dex_engine.fetch_v3_quote("Camelot_V3", 5.0, "PENDLE", "USDC", chain_id=42161, trading_mode="LIVE")
            q_uni = dex_engine.fetch_v3_quote("Uniswap_V3", 5.0, "PENDLE", "USDC", chain_id=42161, trading_mode="LIVE")
        self.assertAlmostEqual(q_uni["spot_price"], 0.908, delta=0.05)
        self.assertEqual(q_uni["fee_tier_bps"], 3000)

        # Also reject excessive >3000 bps V3 fee tier & empty reverse quote even if factory wasn't queried
        dex_engine._MISSING_PAIR_CACHE.clear()
        dex_engine._V3_POOL_ADDR_CACHE.clear()
        def _fake_high_fee_quoter(to_addr, calldata, block="latest", chain_id=None):
            t = str(to_addr or "").lower()
            cd = str(calldata or "").lower()
            if t == cam_quoter:
                tok_in = "0x" + cd[10:74][-40:]
                if tok_in == usdc_addr:
                    return "0x" + hex(int(0.5512 * 1e18))[2:].zfill(64) + hex(15000)[2:].zfill(64)
                return "0x"
            return "0x"
        with patch("dex_engine.eth_call", side_effect=_fake_high_fee_quoter):
            with self.assertRaises(RuntimeError):
                dex_engine.fetch_v3_quote("Camelot_V3", 5.0, "PENDLE", "USDC", chain_id=42161, trading_mode="LIVE")

        # 2. Cross-DEX live outlier filter rejects distorted QUOTE_ONLY +865% quote against healthy EXECUTABLE reference
        filtered_pendle = dex_engine._filter_sane_live_pair_quotes(
            {
                "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 0.908, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                "Camelot_V3": {"dex": "Camelot_V3", "spot_price": 8.935, "execution_status": "QUOTE_ONLY", "source": "on-chain-rpc"},
            },
            trading_mode="LIVE",
        )
        self.assertIn("Uniswap_V3", filtered_pendle)
        self.assertNotIn("Camelot_V3", filtered_pendle)

        # 3. Spread cap applies to PENDLE/USDC, ARB/USDC, GMX/USDC & Auto-Best skips QUOTE_ONLY/UNREALISTIC routes
        self.assertTrue(arbitrage.is_spread_capped_pair("PENDLE/USDC"))
        self.assertTrue(arbitrage.is_spread_capped_pair("ARB/USDC"))
        self.assertTrue(arbitrage.is_spread_capped_pair("GMX/USDC"))

        def fake_mixed_auto_quotes(amount_usdt, base_sym="WETH", quote_sym="USDC", chain_id=None, trading_mode=None):
            pair = f"{base_sym}/{quote_sym}"
            if pair == "PENDLE/USDC":
                return {
                    "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 0.908, "base_reserve": 500_000.0, "quote_reserve": 454_000.0, "fee_pct": 0.30, "fee_tier_bps": 3000, "is_v3": True, "execution_status": "QUOTE_ONLY", "source": "on-chain-rpc"},
                    "Camelot_V3": {"dex": "Camelot_V3", "spot_price": 8.935, "base_reserve": 500_000.0, "quote_reserve": 4_467_500.0, "fee_pct": 1.50, "fee_tier_bps": 15000, "is_v3": True, "execution_status": "QUOTE_ONLY", "source": "on-chain-rpc"},
                }
            if pair == "WETH/USDC":
                return {
                    "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 2100.0, "base_reserve": 2000.0, "quote_reserve": 4_200_000.0, "fee_pct": 0.30, "fee_tier_bps": 3000, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                    "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 2124.0, "base_reserve": 2000.0, "quote_reserve": 4_248_000.0, "fee_pct": 0.30, "fee_tier_bps": 3000, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                }
            return {
                "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 1.0000, "base_reserve": 1_000_000.0, "quote_reserve": 1_000_000.0, "fee_pct": 0.30, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 1.0005, "base_reserve": 1_000_000.0, "quote_reserve": 1_000_500.0, "fee_pct": 0.30, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            }

        client, hdrs = self._login_client(self.uid1, "alice_step5")
        client.post("/api/settings", json={"chain_id": 42161, "trading_mode": "LIVE", "trade_amount": 5.0}, headers=hdrs)
        client.post("/api/pair/switch", json={"symbol": "AUTO", "chain_id": 42161}, headers=hdrs)
        arbitrage._MARKET_CACHE.clear()
        with patch("arbitrage.get_all_dex_quotes", side_effect=fake_mixed_auto_quotes), \
             patch("dex_engine.get_all_dex_quotes", side_effect=fake_mixed_auto_quotes), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.023, "gas_cost_usd": 0.012, "l2_gas_cost_usd": 0.012, "l1_fee_usd": 0.001, "is_gas_acceptable": True}), \
             patch("config.is_v3_adapter_configured", return_value=False):
            pendle_eval = arbitrage._evaluate_single_pair(
                "PENDLE", "USDC", "PENDLE/USDC", 5.0, 42161, "arbitrum", "Arbitrum One", "LIVE", "LIVE"
            )
            self.assertTrue(pendle_eval["best_route"]["unrealistic_spread_guard"])
            self.assertFalse(pendle_eval["is_profitable"])
            self.assertEqual(pendle_eval["best_route"]["execution_status"], "QUOTE_ONLY")

            mkt_auto = client.get("/api/market?chain_id=42161&symbol=AUTO").get_json()
            ap_auto = client.get("/api/market/all-pairs?chain_id=42161&trade_amount=5").get_json()
            self.assertEqual(mkt_auto["symbol"], "WETH/USDC")
            self.assertEqual(mkt_auto["data"]["best_route"]["execution_status"], "EXECUTABLE")
            self.assertEqual(mkt_auto["data"]["best_route"]["buy_dex"], "Uniswap_V2")
            self.assertEqual(mkt_auto["data"]["best_route"]["sell_dex"], "SushiSwap_V2")
            self.assertEqual(ap_auto["active_symbol"], "WETH/USDC")
            self.assertEqual(ap_auto["best_pair"]["execution_status"], "EXECUTABLE")

    def test_native_v3_contract_upgrade_marks_v3_executable_encodes_v3_calldata_and_triangular_v3(self):
        """Native V3 DexArbitrage contract marks active V3 routes EXECUTABLE, encodes 14-field V3 calldata, and scans V3 triangular cycles."""
        import dex_engine
        import arbitrage
        import live_executor
        from dex_contract import load_dex_arbitrage_artifact
        from scripts.deploy_arbitrum import deploy_arbitrum_dex_arbitrage

        # 1. Verify Arbitrum One V3 routers & router_type mappings + updated DexArbitrage artifact
        arb = config.CHAIN_REGISTRY[42161]
        self.assertEqual(arb["v3_protocols"]["Uniswap_V3"]["swap_router"], "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45")
        self.assertEqual(arb["v3_protocols"]["PancakeSwap_V3"]["swap_router"], "0x1b81D678ffb9C0263b24A97847620C99d213eB14")
        self.assertEqual(arb["v3_protocols"]["Camelot_V3"]["swap_router"], "0x1F721E2E82F6676fce4eA07A5958cF098D339e18")
        self.assertEqual(config.get_dex_router_type("Uniswap_V2", 42161), config.ROUTER_TYPE_V2)
        self.assertEqual(config.get_dex_router_type("Uniswap_V3", 42161, ignore_adapter=True), config.ROUTER_TYPE_UNISWAP_V3)
        self.assertEqual(config.get_dex_router_type("PancakeSwap_V3", 42161, ignore_adapter=True), config.ROUTER_TYPE_PANCAKESWAP_V3)
        self.assertEqual(config.get_dex_router_type("Camelot_V3", 42161, ignore_adapter=True), config.ROUTER_TYPE_CAMELOT_V3)

        art = load_dex_arbitrage_artifact()
        fn_names = {e.get("name") for e in art["abi"] if e.get("type") == "function"}
        self.assertTrue({"supportsV3", "executeArbitrageV3", "simulateArbitrageV3"}.issubset(fn_names))
        self.assertTrue(callable(deploy_arbitrum_dex_arbitrage))

        # 2. Once V3-enabled DexArbitrage contract (supportsV3() == true) is configured, verified V3 quotes flip QUOTE_ONLY -> EXECUTABLE
        client, hdrs = self._login_client(self.uid1, "alice_step5")
        v3_contract = "0x3333333333333333333333333333333333333333"
        database.save_bot_setting("chain_id", 42161, user_id=self.uid1)
        database.save_bot_setting("wallet_address", "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", user_id=self.uid1)
        database.save_user_contract_address(42161, v3_contract, user_id=self.uid1)

        dex_engine._V3_CONTRACT_SUPPORT_CACHE.clear()
        dex_engine._MISSING_PAIR_CACHE.clear()
        dex_engine._V3_POOL_ADDR_CACHE.clear()

        usdc_addr = arb["tokens"]["USDC"]["address"].lower()
        weth_addr = arb["tokens"]["WETH"]["address"].lower()
        import math
        sqrt_weth_2500 = int(math.sqrt(2500.0 * (10 ** (6 - 18))) * (1 << 96))

        def _fake_v3_and_support_eth_call(to_addr, calldata, block="latest", chain_id=None):
            t = str(to_addr or "").lower()
            cd = str(calldata or "").lower()
            if t == v3_contract.lower() and cd.startswith("0xf05ee0aa"):
                return "0x" + ("0" * 63) + "1"
            if t == arb["v3_protocols"]["Uniswap_V3"]["quoter_v2"].lower():
                t_in = "0x" + cd[10:74][-40:]
                amt_in = int(cd[138:202], 16)
                if t_in == usdc_addr:
                    return "0x" + hex(int((5.0 / 2500.0) * 1e18))[2:].zfill(64) + hex(sqrt_weth_2500)[2:].zfill(64) + hex(1)[2:].zfill(64) + hex(95_000)[2:].zfill(64)
                return "0x" + hex(int((amt_in / 1e18) * 2498.0 * 1e6))[2:].zfill(64) + hex(sqrt_weth_2500)[2:].zfill(64) + hex(1)[2:].zfill(64) + hex(95_000)[2:].zfill(64)
            return "0x"

        with patch.object(config, "ARBITRAGE_CONTRACT_ADDRESS", v3_contract), \
             patch.dict(os.environ, {"UNISWAP_V3_ADAPTER_ADDRESS": "", "PANCAKESWAP_V3_ADAPTER_ADDRESS": "", "CAMELOT_V3_ADAPTER_ADDRESS": ""}), \
             patch.dict(arb["v3_protocols"]["Uniswap_V3"], {"adapter_address": ""}), \
             patch.dict(arb["v3_protocols"]["PancakeSwap_V3"], {"adapter_address": ""}), \
             patch.dict(arb["v3_protocols"]["Camelot_V3"], {"adapter_address": ""}), \
             patch("dex_engine.eth_call", side_effect=_fake_v3_and_support_eth_call):
            q_uni_v3 = dex_engine.fetch_v3_quote("Uniswap_V3", 5.0, "WETH", "USDC", chain_id=42161, trading_mode="LIVE")
        self.assertEqual(q_uni_v3["execution_status"], "EXECUTABLE")
        self.assertTrue(q_uni_v3["v3_native_supported"])
        self.assertEqual(q_uni_v3["router_type"], config.ROUTER_TYPE_UNISWAP_V3)

        # 3. build_unsigned_arbitrage_tx encodes 14-field executeArbitrage(ArbitrageParamsV3) (0x8b9065c5) for V3->V3 and V3->V2
        from unittest.mock import MagicMock
        from web3 import Web3
        real_w3 = Web3()
        real_contract = real_w3.eth.contract(address=Web3.to_checksum_address(v3_contract), abi=art["abi"])
        mock_arb = MagicMock()
        mock_arb.functions.supportsV3.return_value.call.return_value = True
        mock_arb.functions.simulateArbitrageV3.return_value.call.return_value = (True, 250_000, 2_000_000_000_000_000, 5_250_000)
        mock_arb.functions.simulateArbitrage.return_value.call.return_value = (True, 250_000, 2_000_000_000_000_000, 5_250_000)
        mock_arb.functions.executeArbitrage.return_value.estimate_gas.return_value = 260_000
        mock_arb.encode_abi.side_effect = lambda fn_name, args: real_contract.encode_abi(fn_name, args=args)

        mock_w3 = MagicMock()
        mock_w3.eth.gas_price = 20_000_000
        mock_w3.eth.contract.return_value = mock_arb

        with patch("live_executor.get_w3", return_value=mock_w3), \
             patch.dict(os.environ, {"UNISWAP_V3_ADAPTER_ADDRESS": "", "PANCAKESWAP_V3_ADAPTER_ADDRESS": "", "CAMELOT_V3_ADAPTER_ADDRESS": ""}):
            utx_v3_v3 = live_executor.build_unsigned_arbitrage_tx({
                "user_id": self.uid1, "chain_id": 42161,
                "buy_dex": "Uniswap_V3", "sell_dex": "PancakeSwap_V3",
                "buy_fee_tier_bps": 100, "sell_fee_tier_bps": 500,
                "token_pair": "WETH/USDC", "amount_in": 5.0,
                "buy_price": 2500.0, "eth_price_usdt": 2500.0, "gas_cost_usdt": 0.012,
            }, chain_id=42161, user_id=self.uid1)
            self.assertTrue(utx_v3_v3["success"], msg=utx_v3_v3)
            self.assertTrue(utx_v3_v3["unsigned_tx"]["is_v3_params"])
            self.assertTrue(utx_v3_v3["unsigned_tx"]["data"].startswith("0x8b9065c5"))
            self.assertEqual(utx_v3_v3["unsigned_tx"]["params"]["buyRouterType"], 1)
            self.assertEqual(utx_v3_v3["unsigned_tx"]["params"]["sellRouterType"], 2)
            self.assertEqual(utx_v3_v3["unsigned_tx"]["params"]["buyFee"], 100)
            self.assertEqual(utx_v3_v3["unsigned_tx"]["params"]["sellFee"], 500)

            utx_v3_v2 = live_executor.build_unsigned_arbitrage_tx({
                "user_id": self.uid1, "chain_id": 42161,
                "buy_dex": "Camelot_V3", "sell_dex": "SushiSwap_V2",
                "buy_fee_tier_bps": 300,
                "token_pair": "ARB/USDC", "amount_in": 5.0,
                "buy_price": 0.85, "eth_price_usdt": 2500.0, "gas_cost_usdt": 0.012,
            }, chain_id=42161, user_id=self.uid1)
            self.assertTrue(utx_v3_v2["success"], msg=utx_v3_v2)
            self.assertEqual(utx_v3_v2["unsigned_tx"]["params"]["buyRouterType"], 3)
            self.assertEqual(utx_v3_v2["unsigned_tx"]["params"]["sellRouterType"], 0)

            # Legacy V2-only deployment (supportsV3() == False) fails closed for V3 routes
            mock_arb.functions.supportsV3.return_value.call.return_value = False
            blocked_legacy = live_executor.build_unsigned_arbitrage_tx({
                "user_id": self.uid1, "chain_id": 42161,
                "buy_dex": "Uniswap_V3", "sell_dex": "PancakeSwap_V3",
                "token_pair": "WETH/USDC", "amount_in": 5.0,
                "buy_price": 2500.0, "eth_price_usdt": 2500.0, "gas_cost_usdt": 0.012,
            }, chain_id=42161, user_id=self.uid1)
            self.assertFalse(blocked_legacy["success"])
            self.assertEqual(blocked_legacy["status"], "V3_ADAPTER_REQUIRED")

        # 4. Triangular V3 scanning covers USDC -> WETH -> {ARB, GMX, PENDLE} -> USDC using low-fee V3 pools
        tri_quotes = {
            "WETH/USDC": {
                "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 2500.0, "base_reserve": 4000.0, "quote_reserve": 10_000_000.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            },
            "ARB/WETH": {
                "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 0.0004, "base_reserve": 10_000_000.0, "quote_reserve": 4000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            },
            "ARB/USDC": {
                "PancakeSwap_V3": {"dex": "PancakeSwap_V3", "spot_price": 1.02, "base_reserve": 10_000_000.0, "quote_reserve": 10_200_000.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            },
            "GMX/WETH": {
                "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 0.010, "base_reserve": 400_000.0, "quote_reserve": 4000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            },
            "GMX/USDC": {
                "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 25.4, "base_reserve": 400_000.0, "quote_reserve": 10_160_000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            },
            "PENDLE/WETH": {
                "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 0.001, "base_reserve": 4_000_000.0, "quote_reserve": 4000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            },
            "PENDLE/USDC": {
                "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 2.53, "base_reserve": 4_000_000.0, "quote_reserve": 10_120_000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            },
        }
        tri_res = arbitrage.compute_triangular_opportunities(
            quotes_by_pair=tri_quotes, trade_amount=10.0,
            chain_id=42161, chain_name="arbitrum", chain_label="Arbitrum One",
            gas_cost_usdt=0.01, gas_price_gwei=0.02, eth_price_usdt=2500.0, mode="LIVE",
        )
        tri_paths = {r["path"] for r in tri_res}
        self.assertIn("USDC -> WETH -> ARB -> USDC", tri_paths)
        self.assertIn("USDC -> WETH -> GMX -> USDC", tri_paths)
        self.assertIn("USDC -> WETH -> PENDLE -> USDC", tri_paths)
        self.assertTrue(any(r["is_profitable"] and r["funding_token"] == "USDC" for r in tri_res))


if __name__ == "__main__":
    unittest.main()
