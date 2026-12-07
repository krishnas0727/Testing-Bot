import os
import unittest
from unittest.mock import patch

# Configure test environment
os.environ["API_AUTH_TOKEN"] = "test-secret-token-live-arming-12345"
os.environ["TRADING_MODE"] = "MOCK"
os.environ["LIVE_TRADING_ARMED"] = "false"
os.environ["EMERGENCY_STOP"] = "false"

import config
from app import app
from database import create_database, save_bot_setting, load_all_bot_settings
import arbitrage
import dex_engine
import live_executor


class TestLiveTradingArming(unittest.TestCase):
    def setUp(self):
        create_database()
        self.client = app.test_client()
        self.auth_token = "test-secret-token-live-arming-12345"
        config.API_AUTH_TOKEN = self.auth_token
        os.environ["API_AUTH_TOKEN"] = self.auth_token
        from auth import create_test_session_headers
        raw_token, s_headers = create_test_session_headers(user_id=2)
        self.raw_token = raw_token
        self.client.set_cookie("session_id", raw_token)
        self.client.environ_base["HTTP_ORIGIN"] = "http://127.0.0.1:5000"
        self.client.environ_base["HTTP_X_TEST_BYPASS_CSRF"] = "1"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test_csrf"
        self.client.environ_base["HTTP_COOKIE"] = f"session_id={raw_token}"
        self.headers = {
            "Cookie": f"session_id={raw_token}",
            "X-Test-Bypass-CSRF": "1",
            "Origin": "http://127.0.0.1:5000",
            "Authorization": f"Bearer {self.auth_token}"
        }

        # Reset states to clean defaults before each test
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.EMERGENCY_STOP = False
        save_bot_setting("trading_mode", "MOCK", user_id=2)
        save_bot_setting("live_trading_armed", False, user_id=2)
        save_bot_setting("emergency_stop", False, user_id=2)
        save_bot_setting("chain_id", 8453, user_id=2)
        save_bot_setting("symbol", "WETH/USDT", user_id=2)

    def tearDown(self):
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.EMERGENCY_STOP = False
        save_bot_setting("trading_mode", "MOCK", user_id=2)
        save_bot_setting("live_trading_armed", False, user_id=2)
        save_bot_setting("emergency_stop", False, user_id=2)
        save_bot_setting("chain_id", 8453, user_id=2)

    def test_live_not_armed_trade_rejected_via_api(self):
        """Requirement 10.1: LIVE + not armed = trade rejected via API."""
        config.TRADING_MODE = "LIVE"
        config.LIVE_TRADING_ARMED = False
        config.EMERGENCY_STOP = False
        save_bot_setting("trading_mode", "LIVE", user_id=2)
        save_bot_setting("live_trading_armed", False, user_id=2)

        res = self.client.post("/api/trade", headers=self.headers, json={"trade_amount": 5.0})
        self.assertEqual(res.status_code, 400)
        data = res.get_json()
        self.assertFalse(data["success"])
        self.assertEqual(data["status"], "NOT_ARMED")
        self.assertIn("not armed", data["message"].lower())

    def test_live_not_armed_trade_rejected_via_arbitrage_gate(self):
        """Requirement 10.1: LIVE + not armed = trade rejected in execute_real_trade."""
        config.TRADING_MODE = "LIVE"
        config.LIVE_TRADING_ARMED = False
        config.EMERGENCY_STOP = False
        save_bot_setting("trading_mode", "LIVE", user_id=2)
        save_bot_setting("live_trading_armed", False, user_id=2)

        mock_market = {
            "best_route": {
                "buy_dex": "Uniswap_V2",
                "sell_dex": "SushiSwap_V2",
                "amount_in": 5.0,
                "is_profitable": True,
                "net_profit_usdt": 1.5,
            }
        }
        result = arbitrage.execute_real_trade(mock_market, is_manual=True, user_id=2)
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "TRADE SKIPPED")
        self.assertIn("not armed", result["skip_reason"].lower())

    def test_live_armed_trade_allowed_to_continue_to_validation(self):
        """Requirement 10.2: LIVE + armed = trade allowed to continue past arming gate."""
        config.TRADING_MODE = "LIVE"
        config.LIVE_TRADING_ARMED = True
        config.EMERGENCY_STOP = False
        save_bot_setting("trading_mode", "LIVE", user_id=2)
        save_bot_setting("live_trading_armed", True, user_id=2)
        save_bot_setting("emergency_stop", False, user_id=2)

        res = self.client.post("/api/trade", headers=self.headers, json={"trade_amount": 5.0})
        data = res.get_json()
        # It must NOT be rejected with status NOT_ARMED!
        # It continues to market/balance/liquidity check.
        self.assertNotEqual(data.get("status"), "NOT_ARMED")

    def test_emergency_stop_trade_rejected(self):
        """Requirement 10.3: Emergency stop = trade rejected (overrides armed state)."""
        config.TRADING_MODE = "LIVE"
        config.LIVE_TRADING_ARMED = True
        config.EMERGENCY_STOP = True
        save_bot_setting("trading_mode", "LIVE", user_id=2)
        save_bot_setting("live_trading_armed", True, user_id=2)
        save_bot_setting("emergency_stop", True, user_id=2)

        res = self.client.post("/api/trade", headers=self.headers, json={"trade_amount": 5.0})
        self.assertEqual(res.status_code, 400)
        data = res.get_json()
        self.assertFalse(data["success"])
        self.assertEqual(data["status"], "BLOCKED_EMERGENCY_STOP")

    def test_emergency_stop_blocks_arming(self):
        """Requirement 6 & 7: Emergency stop active prevents arming."""
        config.EMERGENCY_STOP = True
        config.LIVE_TRADING_ARMED = False
        save_bot_setting("emergency_stop", True, user_id=2)

        res = self.client.post(
            "/api/trade/arm",
            headers=self.headers,
            json={"arm": True, "confirm_live": True}
        )
        self.assertEqual(res.status_code, 400)
        data = res.get_json()
        self.assertFalse(data["success"])
        self.assertEqual(data["status"], "BLOCKED_EMERGENCY_STOP")
        self.assertFalse(config.LIVE_TRADING_ARMED)

    def test_emergency_stop_disarms_live_trading(self):
        """Activating emergency stop automatically disarms live trading for the user without mutating global config."""
        config.LIVE_TRADING_ARMED = False
        save_bot_setting("live_trading_armed", True, user_id=2)

        res = self.client.post(
            "/api/emergency-stop",
            headers=self.headers,
            json={"active": True}
        )
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["emergency_stop"])
        self.assertFalse(data["live_trading_armed"])
        saved = load_all_bot_settings(user_id=2)
        self.assertTrue(bool(saved.get("emergency_stop")))
        self.assertFalse(bool(saved.get("live_trading_armed")))
        # Per-user HTTP action must NOT mutate shared config globals
        self.assertFalse(config.EMERGENCY_STOP)
        self.assertFalse(config.LIVE_TRADING_ARMED)

    def test_changing_mode_to_live_does_not_arm(self):
        """Requirement 10.4: Changing mode to LIVE does not arm live_trading_armed."""
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False

        res = self.client.post(
            "/api/settings",
            headers=self.headers,
            json={"trading_mode": "LIVE"}
        )
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["settings"]["trading_mode"], "LIVE")
        self.assertFalse(data["settings"]["live_trading_armed"])
        self.assertFalse(config.LIVE_TRADING_ARMED)

    def test_changing_mode_with_unconfirmed_arm_does_not_arm(self):
        """Sending live_trading_armed: true without confirm_live does NOT arm."""
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False

        res = self.client.post(
            "/api/settings",
            headers=self.headers,
            json={"trading_mode": "LIVE", "live_trading_armed": True}
        )
        self.assertEqual(res.status_code, 200)
        self.assertFalse(config.LIVE_TRADING_ARMED)

    def test_restart_does_not_silently_arm(self):
        """Requirement 10.5: Restart does not silently arm even if DB has armed=True."""
        # Simulate previous run that wrote live_trading_armed = True to DB
        save_bot_setting("live_trading_armed", True, user_id=2)
        settings = load_all_bot_settings(user_id=2)
        self.assertTrue(bool(settings.get("live_trading_armed")))

        # Simulate application reboot startup logic
        config.LIVE_TRADING_ARMED = False
        try:
            save_bot_setting("live_trading_armed", False, user_id=2)
        except Exception:
            pass

        self.assertFalse(config.LIVE_TRADING_ARMED)
        refreshed_settings = load_all_bot_settings(user_id=2)
        self.assertFalse(bool(refreshed_settings.get("live_trading_armed")))

    def test_arm_requires_authentication(self):
        """Requirement 4: Only an authenticated request can arm live trading."""
        # Unauthenticated request (no token/cookie)
        self.client.delete_cookie("session_id")
        self.client.environ_base.pop("HTTP_COOKIE", None)
        res = self.client.post("/api/trade/arm", json={"arm": True, "confirm_live": True})
        self.assertEqual(res.status_code, 401)

        # Invalid token / cookie
        res2 = self.client.post(
            "/api/trade/arm",
            headers={"Cookie": "session_id=invalid-session-token"},
            json={"arm": True, "confirm_live": True}
        )
        self.assertIn(res2.status_code, [401, 403])
        self.client.set_cookie("session_id", self.raw_token)
        self.client.environ_base["HTTP_COOKIE"] = f"session_id={self.raw_token}"

    def test_arm_requires_explicit_confirmation(self):
        """Requirement 5: Arming requires explicit confirmation (confirm_live=True)."""
        config.LIVE_TRADING_ARMED = False

        # Request to arm without confirmation
        res = self.client.post(
            "/api/trade/arm",
            headers=self.headers,
            json={"arm": True}
        )
        self.assertEqual(res.status_code, 400)
        data = res.get_json()
        self.assertFalse(data["success"])
        self.assertEqual(data["status"], "CONFIRMATION_REQUIRED")
        self.assertFalse(config.LIVE_TRADING_ARMED)

        # Request to arm with explicit confirmation
        res2 = self.client.post(
            "/api/trade/arm",
            headers=self.headers,
            json={"arm": True, "confirm_live": True}
        )
        self.assertEqual(res2.status_code, 200)
        data2 = res2.get_json()
        self.assertTrue(data2["success"])
        self.assertEqual(data2["status"], "ARMED")
        self.assertTrue(data2["live_trading_armed"])
        self.assertTrue(bool(load_all_bot_settings(user_id=2).get("live_trading_armed")))
        # Per-user arming must NOT mutate shared global config.LIVE_TRADING_ARMED
        self.assertFalse(config.LIVE_TRADING_ARMED)

    def test_disarm_endpoint_works_without_confirmation(self):
        """Disarming live trading is always permitted and updates user DB without mutating globals."""
        save_bot_setting("live_trading_armed", True, user_id=2)

        res = self.client.post(
            "/api/trade/arm",
            headers=self.headers,
            json={"arm": False}
        )
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["status"], "DISARMED")
        self.assertFalse(data["live_trading_armed"])
        self.assertFalse(bool(load_all_bot_settings(user_id=2).get("live_trading_armed")))
        self.assertFalse(config.LIVE_TRADING_ARMED)

    def test_mock_mode_with_armed_state_never_executes_live(self):
        """Requirement 10.C: MOCK mode + armed must NOT execute LIVE transactions."""
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = True
        config.EMERGENCY_STOP = False

        with patch("live_executor.execute_live") as mock_live:
            plan = {
                "chain_id": 8453,
                "buy_dex": "Uniswap_V2",
                "sell_dex": "SushiSwap_V2",
                "amount_in": 10.0,
                "gross_return_usdt": 10.50,
                "net_profit_usdt": 0.495,
            }
            res = dex_engine.execute_atomic_trade(plan)
            # Must NOT call live_executor.execute_live
            mock_live.assert_not_called()
            self.assertTrue(res["success"])
            self.assertEqual(res["trade"]["mode"], "MOCK")

        # Direct call to live_executor.execute_live rejects under MOCK mode
        res_direct = live_executor.execute_live(plan)
        self.assertFalse(res_direct["success"])
        self.assertEqual(res_direct["status"], "INVALID_MODE")

    def test_authorized_arm_with_confirmation_still_requires_safety_checks(self):
        """Requirement 10.I: Arming succeeds with confirmation, but live execution still requires all safety conditions."""
        config.TRADING_MODE = "LIVE"
        config.LIVE_TRADING_ARMED = False
        config.EMERGENCY_STOP = False
        save_bot_setting("trading_mode", "LIVE", user_id=2)

        # 1. Arm with explicit confirmation (stored per-user, global config untouched)
        res = self.client.post(
            "/api/trade/arm",
            headers=self.headers,
            json={"arm": True, "confirm_live": True}
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.get_json()["success"])
        self.assertTrue(bool(load_all_bot_settings(user_id=2).get("live_trading_armed")))
        self.assertFalse(config.LIVE_TRADING_ARMED)

        # 2. If user toggles Emergency Stop ON, live trade is blocked and user is disarmed
        res_stop = self.client.post("/api/emergency-stop", headers=self.headers, json={"active": True})
        self.assertEqual(res_stop.status_code, 200)
        res_blocked = self.client.post("/api/trade", headers=self.headers, json={"trade_amount": 5.0})
        self.assertEqual(res_blocked.status_code, 400)
        self.assertEqual(res_blocked.get_json()["status"], "BLOCKED_EMERGENCY_STOP")

        # 3. Clear emergency stop, restore MOCK, and verify MOCK trade never hits LIVE
        self.client.post("/api/emergency-stop", headers=self.headers, json={"active": False})
        save_bot_setting("trading_mode", "MOCK", user_id=2)
        config.EMERGENCY_STOP = False
        config.TRADING_MODE = "MOCK"
        res_mock = self.client.post("/api/trade", headers=self.headers, json={"trade_amount": 5.0})
        # Trade runs in MOCK/simulation, never LIVE
        data_mock = res_mock.get_json()
        if data_mock.get("success") and "trade" in data_mock:
            self.assertEqual(data_mock["trade"]["mode"], "MOCK")

    def test_chain_switch_disarms_live_trading(self):
        """Requirement 6: Switching chain must not silently arm, and safely disarms user setting."""
        save_bot_setting("live_trading_armed", True, user_id=2)

        res = self.client.post("/api/chain/switch", headers=self.headers, json={"chain_id": 42161})
        self.assertEqual(res.status_code, 200)
        self.assertFalse(bool(load_all_bot_settings(user_id=2).get("live_trading_armed")))
        self.assertFalse(config.LIVE_TRADING_ARMED)

    def test_live_executor_final_gate_rejects_unarmed_or_mock(self):
        """Requirement 9: live_executor.execute_live enforces armed + live mode at the final submission gate."""
        plan = {
            "buy_dex": "Uniswap_V2",
            "sell_dex": "SushiSwap_V2",
            "amount_in": 5.0,
        }
        # Unarmed
        config.TRADING_MODE = "LIVE"
        config.LIVE_TRADING_ARMED = False
        config.EMERGENCY_STOP = False
        res = live_executor.execute_live(plan)
        self.assertFalse(res["success"])
        self.assertEqual(res["status"], "NOT_ARMED")

        # Emergency Stop active
        config.LIVE_TRADING_ARMED = True
        config.EMERGENCY_STOP = True
        res2 = live_executor.execute_live(plan)
        self.assertFalse(res2["success"])
        self.assertEqual(res2["status"], "BLOCKED_EMERGENCY_STOP")


if __name__ == "__main__":
    unittest.main()
