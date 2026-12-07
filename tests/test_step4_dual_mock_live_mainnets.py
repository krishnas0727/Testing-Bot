"""Step 4 unit tests: Dual MOCK + LIVE execution across all Mainnets (1, 42161, 8453, 137),
per-chain contract address resolution, non-custodial UNSIGNED_TX_READY builder, and strict LIVE arming/emergency guards.
"""

import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import database
import auth
import arbitrage
import live_executor
import app as app_module


class Step4DualMockLiveMainnetsTests(unittest.TestCase):
    ADDR_ETH = "0x1111111111111111111111111111111111111111"
    ADDR_ARB = "0x2222222222222222222222222222222222222222"
    ADDR_BASE = "0x3333333333333333333333333333333333333333"
    ADDR_POLY = "0x4444444444444444444444444444444444444444"
    WALLET_A = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    WALLET_B = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = database.DATABASE_NAME
        self._orig_cfg_db = config.DATABASE_NAME
        tmp_db = os.path.join(self._tmp.name, "test_step4.db")
        database.DATABASE_NAME = tmp_db
        config.DATABASE_NAME = tmp_db
        database.create_database()

        self._orig_mode = config.TRADING_MODE
        self._orig_armed = config.LIVE_TRADING_ARMED
        self._orig_auto = config.AUTO_TRADE_ENABLED
        self._orig_emerg = config.EMERGENCY_STOP
        self._orig_pk = config.PRIVATE_KEY
        self._orig_contract = config.ARBITRAGE_CONTRACT_ADDRESS

        self.user_a = database.register_user_atomic("step4_user_a", "step4a@test.local", auth.hash_password("StrongPass123!"))
        self.user_b = database.register_user_atomic("step4_user_b", "step4b@test.local", auth.hash_password("StrongPass123!"))
        self.uid_a = self.user_a["id"]
        self.uid_b = self.user_b["id"]
        self.tok_a, self.hdr_a = auth.create_test_session_headers(user_id=self.uid_a)
        self.tok_b, self.hdr_b = auth.create_test_session_headers(user_id=self.uid_b)
        self.client = app_module.app.test_client()

    def tearDown(self):
        config.TRADING_MODE = self._orig_mode
        config.LIVE_TRADING_ARMED = self._orig_armed
        config.AUTO_TRADE_ENABLED = self._orig_auto
        config.EMERGENCY_STOP = self._orig_emerg
        config.PRIVATE_KEY = self._orig_pk
        config.ARBITRAGE_CONTRACT_ADDRESS = self._orig_contract
        arbitrage._user_last_trade.pop(self.uid_a, None)
        arbitrage._user_last_trade.pop(self.uid_b, None)
        database.DATABASE_NAME = self._orig_db
        config.DATABASE_NAME = self._orig_cfg_db
        self._tmp.cleanup()

    def test_startup_safety_defaults_fail_closed(self):
        """New users default to MOCK, emergency_stop=True, live_trading_armed=False, auto_trade=False."""
        s_a = database.load_all_bot_settings(user_id=self.uid_a)
        self.assertEqual(s_a.get("trading_mode"), "MOCK")
        self.assertTrue(bool(s_a.get("emergency_stop")))
        self.assertFalse(bool(s_a.get("live_trading_armed")))
        self.assertFalse(bool(s_a.get("auto_trade")))

    def test_per_chain_contract_address_resolution_across_all_mainnets(self):
        """Users can store distinct DexArbitrage addresses across Mainnets 1, 42161, 8453, 137."""
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        self.client.set_cookie(cookie_name, self.tok_b)

        for cid, addr in ((1, self.ADDR_ETH), (42161, self.ADDR_ARB), (8453, self.ADDR_BASE), (137, self.ADDR_POLY)):
            res = self.client.post(
                "/api/settings",
                headers=self.hdr_b,
                json={"chain_id": cid, "contract_address": addr},
            )
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.get_json()["settings"]["contract_address"], addr)

        # Switching active chain restores that chain's saved contract address without overwriting others
        for cid, expected in ((1, self.ADDR_ETH), (42161, self.ADDR_ARB), (8453, self.ADDR_BASE), (137, self.ADDR_POLY)):
            sw = self.client.post("/api/chain/switch", headers=self.hdr_b, json={"chain_id": cid})
            self.assertEqual(sw.status_code, 200)
            self.assertEqual(sw.get_json()["contract_address"], expected)
            c_res = self.client.get(f"/api/contract?chain_id={cid}")
            self.assertEqual(c_res.status_code, 200)
            self.assertEqual(c_res.get_json()["contract_address"], expected)

        # User A must remain isolated with empty contract address
        self.client.set_cookie(cookie_name, self.tok_a)
        self.assertEqual(self.client.get("/api/contract?chain_id=8453").get_json()["contract_address"], "")

    def test_build_unsigned_arbitrage_tx_for_all_mainnets_and_api_trade_unsigned_ready(self):
        """build_unsigned_arbitrage_tx encodes 8-field executeArbitrage calldata across 1, 42161, 8453, 137."""
        contracts = {1: self.ADDR_ETH, 42161: self.ADDR_ARB, 8453: self.ADDR_BASE, 137: self.ADDR_POLY}
        database.save_bot_setting("wallet_address", self.WALLET_B, user_id=self.uid_b)
        for cid, caddr in contracts.items():
            database.save_user_contract_address(cid, caddr, user_id=self.uid_b)

        fake_w3 = MagicMock()
        fake_w3.eth.gas_price = 100_000_000
        fake_w3.eth.chain_id = 42161

        def _fake_contract(address, abi):
            c = MagicMock()
            c.functions.simulateArbitrage.return_value.call.return_value = (True, 500_000, 2_000_000_000_000_000, 5_500_000)
            c.functions.executeArbitrage.return_value.estimate_gas.return_value = 210_000
            c.encode_abi.return_value = "0xdeadbeef0001"
            return c

        fake_w3.eth.contract.side_effect = _fake_contract

        with patch("live_executor.get_w3", return_value=fake_w3):
            for cid, caddr in contracts.items():
                plan = {
                    "user_id": self.uid_b,
                    "chain_id": cid,
                    "buy_dex": "Uniswap_V2",
                    "sell_dex": "SushiSwap_V2",
                    "token_pair": "WETH/USDC" if cid == 8453 else "WETH/USDT",
                    "amount_in": 5.0,
                    "buy_price": 2700.0,
                    "eth_price_usdt": 2700.0,
                    "gas_cost_usdt": 0.01,
                }
                res = live_executor.build_unsigned_arbitrage_tx(plan, chain_id=cid, user_id=self.uid_b)
                self.assertTrue(res["success"], msg=f"chain {cid} failed: {res}")
                self.assertEqual(res["status"], "UNSIGNED_TX_READY")
                utx = res["unsigned_tx"]
                self.assertEqual(utx["to"].lower(), caddr.lower())
                self.assertEqual(utx["chainId"], cid)
                self.assertEqual(utx["data"], "0xdeadbeef0001")
                self.assertEqual(len(utx["params"]), 8)

        # POST /api/trade returns UNSIGNED_TX_READY in LIVE mode when PRIVATE_KEY is absent
        config.TRADING_MODE = "MOCK"
        config.LIVE_TRADING_ARMED = False
        config.EMERGENCY_STOP = False
        config.PRIVATE_KEY = ""

        database.save_bot_setting("trading_mode", "LIVE", user_id=self.uid_b)
        database.save_bot_setting("live_trading_armed", True, user_id=self.uid_b)
        database.save_bot_setting("emergency_stop", False, user_id=self.uid_b)
        database.save_bot_setting("chain_id", 8453, user_id=self.uid_b)
        database.save_bot_setting("symbol", "WETH/USDC", user_id=self.uid_b)

        fake_wallet_b = {
            "is_connected": True,
            "wallet_address": self.WALLET_B,
            "total_stable_usdt": 500.0,
            "eth": 0.25,
        }
        mock_market = {
            "chain_id": 8453,
            "arbitrage_available": True,
            "is_profitable": True,
            "best_route": {
                "chain_id": 8453,
                "buy_dex": "Uniswap_V2",
                "sell_dex": "SushiSwap_V2",
                "amount_in": 5.0,
                "buy_price": 2700.0,
                "sell_price": 2800.0,
                "net_profit_usdt": 0.25,
                "is_profitable": True,
                "max_price_impact_pct": 0.1,
                "token_pair": "WETH/USDC",
            },
        }
        mock_quotes = {
            "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 2700.0, "base_reserve": 500.0, "quote_reserve": 1350000.0, "source": "on-chain-rpc"},
            "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 2800.0, "base_reserve": 500.0, "quote_reserve": 1400000.0, "source": "on-chain-rpc"},
        }
        mock_profit = {
            "is_profitable": True,
            "is_gas_acceptable": True,
            "weth_out": 0.00185,
            "usdt_out": 5.25,
            "gross_profit_usdt": 0.25,
            "gas_cost_usdt": 0.005,
            "slippage_cost_usdt": 0.0,
            "net_profit_usdt": 0.245,
            "net_profit_pct": 4.9,
            "buy_impact_pct": 0.05,
            "sell_impact_pct": 0.05,
            "max_price_impact_pct": 0.05,
            "min_usdt_out": 5.22,
        }
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        self.client.set_cookie(cookie_name, self.tok_b)
        with patch("wallet_manager.get_wallet_balances", return_value=fake_wallet_b), \
             patch("wallet_manager.check_token_allowance", return_value=1000.0), \
             patch.object(app_module, "analyze_market", return_value=mock_market), \
             patch("arbitrage.get_all_dex_quotes", return_value=mock_quotes), \
             patch("arbitrage._calculate_net_profit", return_value=mock_profit), \
             patch("live_executor.get_w3", return_value=fake_w3):
            res_trade = self.client.post("/api/trade", headers=self.hdr_b, json={"trade_amount": 5.0, "chain_id": 8453})

        self.assertEqual(res_trade.status_code, 200)
        tj = res_trade.get_json()
        self.assertEqual(tj["status"], "UNSIGNED_TX_READY")
        self.assertEqual(tj["unsigned_tx"]["chainId"], 8453)
        self.assertEqual(tj["unsigned_tx"]["to"].lower(), self.ADDR_BASE.lower())

        # Concurrent User A stays in MOCK mode on Arbitrum 42161 and records a simulated trade
        database.save_bot_setting("trading_mode", "MOCK", user_id=self.uid_a)
        database.save_bot_setting("emergency_stop", False, user_id=self.uid_a)
        database.save_bot_setting("chain_id", 42161, user_id=self.uid_a)
        self.client.set_cookie(cookie_name, self.tok_a)
        mock_market_a = {**mock_market, "chain_id": 42161, "best_route": {**mock_market["best_route"], "chain_id": 42161, "token_pair": "WETH/USDT"}}
        with patch.object(app_module, "analyze_market", return_value=mock_market_a), \
             patch("arbitrage.get_all_dex_quotes", return_value=mock_quotes), \
             patch("arbitrage._calculate_net_profit", return_value=mock_profit):
            res_a = self.client.post("/api/trade", headers=self.hdr_a, json={"trade_amount": 5.0, "chain_id": 42161})
        self.assertEqual(res_a.status_code, 200)
        self.assertEqual(res_a.get_json()["trade"]["status"], "SIMULATED")

    def test_disarmed_or_emergency_stopped_user_blocked_in_live_mode(self):
        """Disarmed user (live_trading_armed=False) or emergency_stop=True strictly blocked in LIVE mode."""
        config.TRADING_MODE = "MOCK"
        config.EMERGENCY_STOP = False
        database.save_bot_setting("trading_mode", "LIVE", user_id=self.uid_b)
        database.save_bot_setting("chain_id", 42161, user_id=self.uid_b)
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        self.client.set_cookie(cookie_name, self.tok_b)

        # 1. emergency_stop=True -> BLOCKED_EMERGENCY_STOP
        database.save_bot_setting("emergency_stop", True, user_id=self.uid_b)
        database.save_bot_setting("live_trading_armed", True, user_id=self.uid_b)
        r1 = self.client.post("/api/trade", headers=self.hdr_b, json={"trade_amount": 5.0})
        self.assertEqual(r1.status_code, 400)
        self.assertEqual(r1.get_json()["status"], "BLOCKED_EMERGENCY_STOP")

        # 2. emergency_stop=False, live_trading_armed=False -> NOT_ARMED
        database.save_bot_setting("emergency_stop", False, user_id=self.uid_b)
        database.save_bot_setting("live_trading_armed", False, user_id=self.uid_b)
        r2 = self.client.post("/api/trade", headers=self.hdr_b, json={"trade_amount": 5.0})
        self.assertEqual(r2.status_code, 400)
        self.assertEqual(r2.get_json()["status"], "NOT_ARMED")


if __name__ == "__main__":
    unittest.main()
