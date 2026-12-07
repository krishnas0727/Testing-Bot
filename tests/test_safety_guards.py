import os
import tempfile
import unittest
from unittest.mock import patch

import config
import arbitrage
import database
from dex_engine import execute_atomic_trade


class DEXSafetyGuardTests(unittest.TestCase):
    def setUp(self):
        self._orig_mode = config.TRADING_MODE
        self._orig_armed = config.LIVE_TRADING_ARMED
        config.TRADING_MODE = "MOCK"
        config.AUTO_TRADE_ENABLED = False
        config.LIVE_TRADING_ARMED = False
        config.EMERGENCY_STOP = False
        database.create_database()
        database.save_bot_setting("chain_id", 8453, user_id=2)
        database.save_bot_setting("symbol", "WETH/USDT", user_id=2)
        database.save_bot_setting("trading_mode", "MOCK", user_id=2)
        database.save_bot_setting("emergency_stop", False, user_id=2)
        database.save_bot_setting("live_trading_armed", False, user_id=2)
        database.save_bot_setting("max_price_impact_pct", 1.0, user_id=2)
        arbitrage._user_last_trade.pop(2, None)

    def tearDown(self):
        config.TRADING_MODE = self._orig_mode
        config.LIVE_TRADING_ARMED = self._orig_armed

    def test_emergency_stop_blocks_execution(self):
        with tempfile.TemporaryDirectory() as data_dir:
            with patch.dict(os.environ, {"DATA_DIR": data_dir}, clear=False):
                # 1. User-level emergency_stop=True blocks MOCK execution
                database.save_bot_setting("emergency_stop", True, user_id=2)
                result_mock = arbitrage.execute_real_trade({
                    "buy_dex": "Uniswap_V2",
                    "sell_dex": "SushiSwap_V2",
                    "amount_in": 5.0,
                    "net_profit_usdt": 0.25,
                    "is_profitable": True,
                }, user_id=2)
                self.assertFalse(result_mock["success"])
                self.assertEqual(result_mock["skip_reason"], "Emergency stop is active")

                # 2. Per-user emergency_stop=True blocks LIVE execution AND global EMERGENCY_STOP=True blocks unscoped calls
                database.save_bot_setting("emergency_stop", True, user_id=2)
                database.save_bot_setting("trading_mode", "LIVE", user_id=2)
                with patch.object(config, "TRADING_MODE", "LIVE"), patch.object(config, "EMERGENCY_STOP", True):
                    result = arbitrage.execute_real_trade({
                        "buy_dex": "Uniswap_V2",
                        "sell_dex": "SushiSwap_V2",
                        "amount_in": 5.0,
                        "net_profit_usdt": 0.25,
                        "is_profitable": True,
                    }, user_id=2)
                    self.assertFalse(result["success"])
                    self.assertEqual(result["skip_reason"], "Emergency stop is active")
                    res_unscoped = execute_atomic_trade({"buy_dex": "Uniswap_V2", "sell_dex": "SushiSwap_V2", "amount_in": 5.0})
                    self.assertFalse(res_unscoped["success"])
                    self.assertEqual(res_unscoped["status"], "BLOCKED_EMERGENCY_STOP")

    def test_mock_mode_is_safe_by_default(self):
        # MOCK mode does not broadcast real transactions
        self.assertEqual(config.TRADING_MODE, "MOCK")
        self.assertFalse(config.LIVE_TRADING_ARMED)
        self.assertFalse(config.AUTO_TRADE_ENABLED)
        self.assertFalse(config.EMERGENCY_STOP)

    def test_mock_mode_executes_simulation_cleanly(self):
        with patch.object(config, "TRADING_MODE", "MOCK"), patch.object(config, "EMERGENCY_STOP", False):
            plan = {
                "buy_dex": "Uniswap_V2",
                "sell_dex": "SushiSwap_V2",
                "amount_in": 100.0,
                "gross_return_usdt": 102.50,
                "net_profit_usdt": 1.50,
            }
            res = execute_atomic_trade(plan)
            self.assertTrue(res["success"])
            self.assertEqual(res["status"], "CONFIRMED")
            self.assertIn("trade", res)
            self.assertEqual(res["trade"]["mode"], "MOCK")
            self.assertGreater(res["trade"]["net_profit"], 0)

    def test_live_trading_refuses_execution_when_not_armed(self):
        with patch.object(config, "TRADING_MODE", "LIVE"), patch.object(config, "LIVE_TRADING_ARMED", False), patch.object(config, "EMERGENCY_STOP", False):
            plan = {
                "buy_dex": "Uniswap_V2",
                "sell_dex": "SushiSwap_V2",
                "amount_in": 100.0,
                "net_profit_usdt": 1.0,
            }
            res = execute_atomic_trade(plan)
            self.assertFalse(res["success"])
            self.assertEqual(res["status"], "NOT_ARMED")

    def test_price_impact_limit_blocks_excessive_impact(self):
        with patch.object(config, "EMERGENCY_STOP", False), patch.object(config, "MAX_PRICE_IMPACT_PCT", 1.0):
            result = arbitrage.execute_real_trade({
                "buy_dex": "Uniswap_V2",
                "sell_dex": "SushiSwap_V2",
                "amount_in": 100.0,
                "net_profit_usdt": 2.50,
                "max_price_impact_pct": 3.5,  # Exceeds 1.0% limit
                "is_profitable": True,
            }, user_id=2)
            self.assertFalse(result["success"])
            self.assertIn("Price impact", result["skip_reason"])

    def test_daily_loss_limit_blocks_execution(self):
        with tempfile.TemporaryDirectory() as data_dir:
            with patch.dict(os.environ, {"DATA_DIR": data_dir}, clear=False):
                with patch("arbitrage.get_today_live_profit", return_value=-15.0), patch.object(config, "MAX_DAILY_LOSS_USDT", 10.0), patch.object(config, "EMERGENCY_STOP", False):
                    result = arbitrage.execute_real_trade({
                        "buy_dex": "Uniswap_V2",
                        "sell_dex": "SushiSwap_V2",
                        "amount_in": 100.0,
                        "net_profit_usdt": 1.5,
                        "is_profitable": True,
                    }, user_id=2)
                    self.assertFalse(result["success"])
                    self.assertIn("Daily net loss", result["skip_reason"])


if __name__ == "__main__":
    unittest.main()
