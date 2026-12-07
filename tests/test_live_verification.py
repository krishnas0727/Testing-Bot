import unittest
from unittest.mock import patch

import config
from database import create_database, save_bot_setting
from live_verification import get_live_verification_status, run_live_verification


class DEXLiveVerificationTests(unittest.TestCase):
    def setUp(self):
        create_database()
        self._orig_mode = config.TRADING_MODE
        self._orig_chain = config.CHAIN_ID
        config.TRADING_MODE = "MOCK"
        config.set_active_chain(8453)
        save_bot_setting("chain_id", 8453, user_id=2)
        save_bot_setting("symbol", "WETH/USDT", user_id=2)
        save_bot_setting("trading_mode", "MOCK", user_id=2)

    def tearDown(self):
        config.TRADING_MODE = self._orig_mode
        config.set_active_chain(self._orig_chain)

    def test_verification_status_structure(self):
        status = get_live_verification_status(user_id=2)
        self.assertIn("enabled", status)
        self.assertIn("trading_mode", status)
        self.assertIn("rpc_connected", status)
        self.assertIn("supported_dexes", status)
        self.assertIn("Uniswap_V2", status["supported_dexes"])
        self.assertIn("SushiSwap_V2", status["supported_dexes"])

    def test_run_verification_requires_explicit_confirmation(self):
        res = run_live_verification(explicit_confirmation=False, user_id=2)
        self.assertFalse(res["success"])
        self.assertEqual(res["status"], "BLOCKED")

    def test_run_verification_succeeds_with_confirmation(self):
        res = run_live_verification(
            buy_dex="Uniswap_V2",
            sell_dex="SushiSwap_V2",
            amount=100.0,
            explicit_confirmation=True,
            user_id=2,
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["verification_status"], "VERIFIED")
        self.assertIn("rpc_status", res)
        self.assertIn("wallet_status", res)
        self.assertIn("simulation", res)


if __name__ == "__main__":
    unittest.main()
