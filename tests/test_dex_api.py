import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from app import app
import config
import database


class DEXApiTests(unittest.TestCase):
    def setUp(self):
        database.create_database()
        self.client = app.test_client()
        self.client.testing = True
        self.test_token = "dex-api-test-token"
        self.orig_token = getattr(config, "API_AUTH_TOKEN", "")
        self.orig_trade_amount = getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0)
        self.orig_min_profit = getattr(config, "MIN_PROFIT_USDT", 0.005)
        self.orig_slippage = getattr(config, "SLIPPAGE_PCT", 0.5)
        self.orig_mode = getattr(config, "TRADING_MODE", "MOCK")
        self.orig_emergency = getattr(config, "EMERGENCY_STOP", False)
        config.TRADING_MODE = "MOCK"
        config.EMERGENCY_STOP = False
        config.API_AUTH_TOKEN = self.test_token
        from auth import create_test_session_headers
        raw_token, _ = create_test_session_headers(user_id=2)
        self.raw_token = raw_token
        self.client.set_cookie("session_id", raw_token)
        self.client.environ_base["HTTP_ORIGIN"] = "http://127.0.0.1:5000"
        self.client.environ_base["HTTP_X_TEST_BYPASS_CSRF"] = "1"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test_csrf"
        self.client.environ_base["HTTP_COOKIE"] = f"session_id={raw_token}"
        self.client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {self.test_token}"
        config.WALLET_ADDRESS = ""
        database.save_bot_setting("wallet_address", "", user_id=2)
        database.save_bot_setting("emergency_stop", False, user_id=2)
        database.save_bot_setting("trading_mode", "MOCK", user_id=2)
        database.save_bot_setting("chain_id", 8453, user_id=2)
        config.set_active_chain(8453)
        # Prevent any test in DEXApiTests from hitting real Gmail SMTP when NOTIFY_EMAIL_ENABLED=true in .env
        self._smtp_guard_patcher = patch("notifier.smtplib.SMTP_SSL")
        self._smtp_guard_patcher.start()
        self.addCleanup(self._smtp_guard_patcher.stop)

    def tearDown(self):
        config.API_AUTH_TOKEN = self.orig_token
        config.DEFAULT_TRADE_AMOUNT = self.orig_trade_amount
        config.MIN_PROFIT_USDT = self.orig_min_profit
        config.SLIPPAGE_PCT = self.orig_slippage
        config.TRADING_MODE = self.orig_mode
        config.EMERGENCY_STOP = self.orig_emergency

    def test_health_check(self):
        res = self.client.get("/api/health")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertIn("mode", data)
        self.assertIn("dexes", data)
        self.assertIn("Uniswap_V2", data["dexes"])

    def test_market_endpoint(self):
        res = self.client.get("/api/market")
        self.assertIn(res.status_code, [200, 503])
        data = res.get_json()
        if res.status_code == 200:
            self.assertTrue(data["success"])
            self.assertIn("data", data)
            self.assertIn("wallet", data)
            self.assertIn("summary", data)

    def test_prices_endpoint(self):
        res = self.client.get("/api/prices")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertIn("quotes", data)
        self.assertIn("prices", data)

    def test_wallet_endpoint(self):
        res = self.client.get("/api/wallet")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertIn("wallet", data)
        self.assertIn("eth", data["wallet"])
        self.assertIn("usdt", data["wallet"])

    def test_contract_metadata_endpoint(self):
        res = self.client.get("/api/contract")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertIn("abi", data)
        self.assertIn("routers", data)

    def test_settings_get_and_post(self):
        res = self.client.get("/api/settings")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertIn("settings", data)

        # Update settings
        update_res = self.client.post("/api/settings", json={
            "trade_amount": 150.0,
            "min_profit": 0.75,
            "slippage_pct": 0.40,
        })
        self.assertEqual(update_res.status_code, 200)
        up_data = update_res.get_json()
        self.assertTrue(up_data["success"])
        self.assertEqual(up_data["settings"]["trade_amount"], 150.0)

    def test_emergency_stop_toggle(self):
        res = self.client.post("/api/emergency-stop", json={"active": True})
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertTrue(data["emergency_stop"])
        # Restore inactive
        self.client.post("/api/emergency-stop", json={"active": False})

    def test_trade_simulate_endpoint(self):
        res = self.client.post("/api/trade/simulate", json={"trade_amount": 100.0})
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertIn("status", data)

    def test_market_summary_zero_when_disconnected_or_emergency(self):
        # 1. Disconnected wallet test
        orig_wallet = config.WALLET_ADDRESS
        config.WALLET_ADDRESS = ""
        database.save_bot_setting("wallet_address", "", user_id=2)
        try:
            res = self.client.get("/api/market")
            if res.status_code == 200:
                summary = res.get_json()["summary"]
                self.assertFalse(summary["is_wallet_connected"])
                self.assertEqual(summary["total_profit"], 0.0)
                self.assertEqual(summary["total_trades"], 0)
        finally:
            config.WALLET_ADDRESS = orig_wallet
            database.save_bot_setting("wallet_address", orig_wallet, user_id=2)

        # 2. Emergency stop active test
        self.client.post("/api/emergency-stop", json={"active": True})
        try:
            res = self.client.get("/api/market")
            if res.status_code == 200:
                summary = res.get_json()["summary"]
                self.assertEqual(summary["total_profit"], 0.0)
                self.assertEqual(summary["total_trades"], 0)
        finally:
            self.client.post("/api/emergency-stop", json={"active": False})

    def test_trades_mode_filtering(self):
        import database
        # Insert a simulated trade and a live trade
        database.save_trade({
            "user_id": 2,
            "tx_hash": "0xsimulated123",
            "mode": "SIMULATION",
            "net_profit": 1.5,
            "status": "CONFIRMED"
        }, user_id=2)
        database.save_trade({
            "user_id": 2,
            "tx_hash": "0xlive456",
            "mode": "LIVE",
            "net_profit": 2.5,
            "status": "CONFIRMED"
        }, user_id=2)

        live_res = self.client.get("/api/trades?mode=LIVE").get_json()
        sim_res = self.client.get("/api/trades?mode=SIMULATION").get_json()

        live_hashes = [t["tx_hash"] for t in live_res["trades"]]
        sim_hashes = [t["tx_hash"] for t in sim_res["trades"]]

        self.assertIn("0xlive456", live_hashes)
        self.assertNotIn("0xsimulated123", live_hashes)

        self.assertIn("0xsimulated123", sim_hashes)
        self.assertNotIn("0xlive456", sim_hashes)

        # Clean up
        database.delete_all_trades(user_id=2)

    def test_wallet_connect_and_disconnect(self):
        # Test valid connect
        res = self.client.post("/api/wallet/connect", json={
            "address": "0x71C8BF422005A3Db0782F434914f6b15Ac5c0c6E"
        })
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["wallet"]["wallet_address"], "0x71C8BF422005A3Db0782F434914f6b15Ac5c0c6E")
        self.assertTrue(data["wallet"]["is_connected"])

        # Verify persistence in SQLite bot_settings (per-user isolation; no global config.WALLET_ADDRESS)
        saved_settings = database.load_all_bot_settings(user_id=2)
        self.assertEqual(saved_settings.get("wallet_address"), "0x71C8BF422005A3Db0782F434914f6b15Ac5c0c6E")

        # Test disconnect
        res_dc = self.client.post("/api/wallet/disconnect", json={})
        self.assertEqual(res_dc.status_code, 200)
        dc_data = res_dc.get_json()
        self.assertTrue(dc_data["success"])
        self.assertFalse(dc_data["wallet"]["is_connected"])
        saved_settings_dc = database.load_all_bot_settings(user_id=2)
        self.assertEqual(saved_settings_dc.get("wallet_address"), "")

        # Test /api/market synchronizes address query param across workers
        res_market = self.client.get("/api/market?address=0x71C8BF422005A3Db0782F434914f6b15Ac5c0c6E")
        self.assertEqual(res_market.status_code, 200)
        market_data = res_market.get_json()
        self.assertTrue(market_data["success"])
        self.assertEqual(market_data["wallet"]["wallet_address"], "0x71C8BF422005A3Db0782F434914f6b15Ac5c0c6E")
        self.assertTrue(market_data["wallet"]["is_connected"])

        # Test invalid format rejection
        res_bad = self.client.post("/api/wallet/connect", json={"address": "invalid_address"})
        self.assertEqual(res_bad.status_code, 400)
        self.assertFalse(res_bad.get_json()["success"])

    def test_base_l2_defaults_and_registry(self):
        """Verify Base L2 (8453) is present in registry with official RPCs and token configs."""
        self.assertIn(8453, config.CHAIN_REGISTRY)
        base_info = config.CHAIN_REGISTRY[8453]
        self.assertEqual(base_info["chain_id"], 8453)
        self.assertEqual(base_info["name"], "base")
        self.assertEqual(base_info["currency"], "ETH")
        self.assertIn("tokens", base_info)
        self.assertIn("WETH", base_info["tokens"])
        self.assertIn("USDC", base_info["tokens"])
        self.assertIn("USDT", base_info["tokens"])

    def test_chain_switch_endpoint(self):
        """Test on-the-fly network switching via /api/chain/switch without mutating global config.CHAIN_ID."""
        orig_global_cid = config.CHAIN_ID
        # Switch to Arbitrum (42161)
        res_arb = self.client.post("/api/chain/switch", json={"chain_id": 42161})
        self.assertEqual(res_arb.status_code, 200)
        data_arb = res_arb.get_json()
        self.assertTrue(data_arb["success"])
        self.assertEqual(data_arb["chain_id"], 42161)
        self.assertEqual(database.load_all_bot_settings(user_id=2).get("chain_id"), 42161)
        self.assertEqual(config.CHAIN_ID, orig_global_cid)

        # Switch to Polygon (137)
        res_poly = self.client.post("/api/chain/switch", json={"chain_id": 137})
        self.assertEqual(res_poly.status_code, 200)
        self.assertEqual(database.load_all_bot_settings(user_id=2).get("chain_id"), 137)
        self.assertEqual(config.CHAIN_ID, orig_global_cid)

        # Switch back to Base L2 (8453)
        res_base = self.client.post("/api/chain/switch", json={"chain_id": 8453})
        self.assertEqual(res_base.status_code, 200)
        self.assertEqual(database.load_all_bot_settings(user_id=2).get("chain_id"), 8453)
        self.assertEqual(config.CHAIN_ID, orig_global_cid)

        # Test invalid chain rejection
        res_invalid = self.client.post("/api/chain/switch", json={"chain_id": 999999})
        self.assertEqual(res_invalid.status_code, 400)
        self.assertFalse(res_invalid.get_json()["success"])

        # Test non-integer chain rejection (returns 400 Bad Request, not 500)
        res_non_int = self.client.post("/api/chain/switch", json={"chain_id": "not_an_int"})
        self.assertEqual(res_non_int.status_code, 400)
        self.assertFalse(res_non_int.get_json()["success"])
        self.assertIn("integer", res_non_int.get_json()["message"].lower())

    def test_chains_api_endpoint(self):
        """Test GET /api/chains returns registry of supported chains."""
        res = self.client.get("/api/chains")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertIn("chains", data)
        self.assertIn("8453", data["chains"])

    def test_all_pairs_endpoint(self):
        """Verify GET /api/market/all-pairs returns multi-pair scan data."""
        res = self.client.get("/api/market/all-pairs")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertIn("pairs", data)
        self.assertIn("chain_id", data)

    def test_switch_pair_endpoint(self):
        """Verify POST /api/pair/switch updates trading pair."""
        orig_symbol = config.SYMBOL
        try:
            res = self.client.post("/api/pair/switch", json={"symbol": "WETH/USDT"})
            self.assertEqual(res.status_code, 200)
            data = res.get_json()
            self.assertTrue(data["success"])
            self.assertEqual(data["symbol"], "WETH/USDT")
            self.assertEqual(database.load_all_bot_settings(user_id=2).get("symbol"), "WETH/USDT")
        finally:
            config.SYMBOL = orig_symbol

    def test_market_api_with_explicit_chain(self):
        """Verify GET /api/market?chain_id=42161 handles explicit chain parameter."""
        res = self.client.get("/api/market?chain_id=42161")
        self.assertIn(res.status_code, (200, 503))

    def test_flashloan_calculate_endpoint(self):
        """Verify POST /api/flashloan/calculate returns Aave V3 simulation."""
        res = self.client.post("/api/flashloan/calculate", json={"amount": 10000.0})
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["borrow_amount_usd"], 10000.0)
        self.assertIn("flashloan_fee_usd", data)
        self.assertIn("net_profit_usd", data)
        self.assertEqual(data["fee_pct"], 0.05)

        # Test invalid amounts return 400 Bad Request
        res_neg = self.client.post("/api/flashloan/calculate", json={"amount": -500.0})
        self.assertEqual(res_neg.status_code, 400)
        self.assertFalse(res_neg.get_json()["success"])

        res_str = self.client.post("/api/flashloan/calculate", json={"amount": "invalid"})
        self.assertEqual(res_str.status_code, 400)
        self.assertFalse(res_str.get_json()["success"])

    def test_trades_export_csv_and_json(self):
        """Verify GET /api/trades/export exports both CSV and JSON formats."""
        # Test JSON export
        res_json = self.client.get("/api/trades/export?format=json")
        self.assertEqual(res_json.status_code, 200)
        data = res_json.get_json()
        self.assertTrue(data["success"])
        self.assertIn("trades", data)

        # Test CSV export
        res_csv = self.client.get("/api/trades/export?format=csv")
        self.assertEqual(res_csv.status_code, 200)
        self.assertEqual(res_csv.content_type, "text/csv; charset=utf-8")
        self.assertIn("Tx Hash", res_csv.get_data(as_text=True))

    def test_execution_logs_endpoint(self):
        """Verify GET /api/execution-logs returns rolling execution diagnostics."""
        res = self.client.get("/api/execution-logs")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertIn("logs", data)
        self.assertIn("execution_status", data)
        self.assertIsInstance(data["logs"], list)

    def test_confirm_live_trade_api_invalid_hash(self):
        """Verify /api/trade/confirm-live validates transaction hash format."""
        res = self.client.post("/api/trade/confirm-live", json={"tx_hash": "invalid"})
        self.assertEqual(res.status_code, 400)
        data = res.get_json()
        self.assertFalse(data["success"])

    def test_confirm_live_trade_api_pending(self):
        """Verify /api/trade/confirm-live handles pending transactions gracefully."""
        from unittest.mock import patch
        valid_hash = "0x" + "a" * 64
        with patch("dex_engine.rpc_call", return_value=None):
            res = self.client.post("/api/trade/confirm-live", json={"tx_hash": valid_hash})
            self.assertEqual(res.status_code, 202)
            data = res.get_json()
            self.assertTrue(data.get("pending"))

    def test_confirm_live_trade_api_reverted(self):
        """Verify /api/trade/confirm-live rejects reverted transactions."""
        from unittest.mock import patch
        valid_hash = "0x" + "b" * 64
        mock_receipt = {"status": "0x0", "gasUsed": "0x5208"}
        with patch("dex_engine.rpc_call", return_value=mock_receipt), \
             patch("app.send_trade_email_async"):
            res = self.client.post("/api/trade/confirm-live", json={"tx_hash": valid_hash})
            self.assertEqual(res.status_code, 400)
            data = res.get_json()
            self.assertEqual(data.get("status"), "REVERTED")

    def test_confirm_live_trade_api_success(self):
        """Verify /api/trade/confirm-live commits verified on-chain DexArbitrage ArbitrageExecuted transactions."""
        from unittest.mock import patch, MagicMock
        valid_hash = "0x" + "c" * 64
        contract_addr = "0x1234567890123456789012345678901234567890"
        mock_receipt = {
            "status": "0x1",
            "gasUsed": "0x249f0", # 150,000 gas
            "effectiveGasPrice": "0x3b9aca00", # 1 Gwei
            "to": contract_addr,
        }
        mock_arb_contract = MagicMock()
        mock_arb_contract.events.ArbitrageExecuted.return_value.process_receipt.return_value = [
            {"args": {"netProfit": 1_500_000}}
        ]
        mock_w3 = MagicMock()
        mock_w3.to_checksum_address.side_effect = lambda x: x
        mock_w3.eth.contract.return_value = mock_arb_contract

        orig_addr = getattr(config, "ARBITRAGE_CONTRACT_ADDRESS", "")
        try:
            config.ARBITRAGE_CONTRACT_ADDRESS = contract_addr
            with patch("dex_engine.rpc_call", return_value=mock_receipt), \
                 patch("live_executor.get_w3", return_value=mock_w3):
                res = self.client.post("/api/trade/confirm-live", json={
                    "tx_hash": valid_hash,
                    "chain_id": 8453,
                    "buy_dex": "Uniswap_V2",
                    "sell_dex": "SushiSwap_V2",
                    "token_pair": "WETH/USDC",
                    "amount_in": 10.0,
                })
                self.assertEqual(res.status_code, 200)
                data = res.get_json()
                self.assertTrue(data["success"])
                self.assertEqual(data["trade"]["tx_hash"], valid_hash)
                self.assertEqual(data["trade"]["mode"], "LIVE")
                self.assertEqual(data["trade"]["status"], "CONFIRMED")
                self.assertGreater(data["trade"]["gas_used"], 0)
        finally:
            config.ARBITRAGE_CONTRACT_ADDRESS = orig_addr

    def test_confirm_live_trade_rejects_direct_router_swap(self):
        """Task 3: Direct single-leg DEX router swaps cannot be confirmed as arbitrage trades."""
        from unittest.mock import patch
        valid_hash = "0x" + "d" * 64
        # 'to' points directly to Uniswap V2 router on Base (0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24)
        mock_receipt = {
            "status": "0x1",
            "gasUsed": "0x249f0",
            "effectiveGasPrice": "0x3b9aca00",
            "to": "0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24"
        }
        with patch("dex_engine.rpc_call", return_value=mock_receipt):
            res = self.client.post("/api/trade/confirm-live", json={
                "tx_hash": valid_hash,
                "chain_id": 8453,
                "buy_dex": "Uniswap_V2",
                "sell_dex": "SushiSwap_V2",
                "token_pair": "WETH/USDC",
                "amount_in": 10.0,
                "expected_profit": 0.50,
                "gross_profit": 0.60
            })
            self.assertEqual(res.status_code, 400)
            data = res.get_json()
            self.assertFalse(data["success"])
            self.assertEqual(data["status"], "DIRECT_ROUTER_SWAP_REJECTED")
            self.assertIn("DEX router", data["message"])

    def test_confirm_live_trade_requires_contract_event_when_contract_configured(self):
        """Task 3: Enforce that receipt emitted ArbitrageExecuted when ARBITRAGE_CONTRACT_ADDRESS is configured."""
        from unittest.mock import patch
        valid_hash = "0x" + "e" * 64
        mock_receipt = {
            "status": "0x1",
            "gasUsed": "0x249f0",
            "effectiveGasPrice": "0x3b9aca00",
            "to": "0x1234567890123456789012345678901234567890"
        }
        orig_addr = getattr(config, "ARBITRAGE_CONTRACT_ADDRESS", "")
        try:
            config.ARBITRAGE_CONTRACT_ADDRESS = "0x1234567890123456789012345678901234567890"
            with patch("dex_engine.rpc_call", return_value=mock_receipt):
                res = self.client.post("/api/trade/confirm-live", json={
                    "tx_hash": valid_hash,
                    "chain_id": 8453,
                    "buy_dex": "Uniswap_V2",
                    "sell_dex": "SushiSwap_V2",
                    "token_pair": "WETH/USDC",
                    "amount_in": 10.0,
                    "expected_profit": 0.50,
                    "gross_profit": 0.60
                })
                self.assertEqual(res.status_code, 400)
                data = res.get_json()
                self.assertFalse(data["success"])
                self.assertEqual(data["status"], "UNVERIFIED_ARBITRAGE_RECEIPT")
        finally:
            config.ARBITRAGE_CONTRACT_ADDRESS = orig_addr

    def test_confirm_live_trade_rejects_mismatched_recipient_contract(self):
        """Enforce that receipt.to must match ARBITRAGE_CONTRACT_ADDRESS when configured."""
        from unittest.mock import patch
        valid_hash = "0x" + "f" * 64
        mock_receipt = {
            "status": "0x1",
            "gasUsed": "0x249f0",
            "effectiveGasPrice": "0x3b9aca00",
            "to": "0x9999999999999999999999999999999999999999"
        }
        orig_addr = getattr(config, "ARBITRAGE_CONTRACT_ADDRESS", "")
        try:
            config.ARBITRAGE_CONTRACT_ADDRESS = "0x1234567890123456789012345678901234567890"
            with patch("dex_engine.rpc_call", return_value=mock_receipt):
                res = self.client.post("/api/trade/confirm-live", json={
                    "tx_hash": valid_hash,
                    "chain_id": 8453,
                    "buy_dex": "Uniswap_V2",
                    "sell_dex": "SushiSwap_V2",
                    "token_pair": "WETH/USDC",
                    "amount_in": 10.0,
                    "expected_profit": 0.50,
                    "gross_profit": 0.60
                })
                self.assertEqual(res.status_code, 400)
                data = res.get_json()
                self.assertFalse(data["success"])
                self.assertEqual(data["status"], "INVALID_RECIPIENT_CONTRACT")
                self.assertIn("does not match", data["message"])
        finally:
            config.ARBITRAGE_CONTRACT_ADDRESS = orig_addr

    def test_settings_private_key_handling(self):
        """Verify /api/settings rejects private_key submission and safely clears legacy key."""
        test_pk = "0x" + "1" * 64
        try:
            res = self.client.post("/api/settings", json={"private_key": test_pk})
            self.assertEqual(res.status_code, 400)
            data = res.get_json()
            self.assertFalse(data["success"])
            self.assertNotIn(test_pk, res.get_data(as_text=True))

            # Clear private key
            config.PRIVATE_KEY = test_pk
            res_clear = self.client.post("/api/settings", json={"private_key": ""})
            self.assertEqual(res_clear.status_code, 200)
            data_clear = res_clear.get_json()
            self.assertFalse(data_clear["settings"]["has_private_key"])
            self.assertEqual(config.PRIVATE_KEY, "")
        finally:
            config.PRIVATE_KEY = ""

    def test_live_spreads_endpoint_cache_and_dashboard_ui(self):
        """Verify GET /api/live-spreads evaluates all 6 Arbitrum pairs, caches for 4s, and renders UI table."""
        import app as app_mod

        app_mod._LIVE_SPREADS_CACHE.clear()
        sample_map = {
            "ARB/USDC": {"buy_dex": "Camelot_V3", "sell_dex": "Uniswap_V3", "buy_price": 0.2512, "sell_price": 0.2523, "spread_pct": 0.45, "net_profit_usdt": 0.011, "dex_fees_usdt": 0.0037, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
            "WETH/USDC": {"buy_dex": "Uniswap_V3", "sell_dex": "Camelot_V3", "buy_price": 1474.1, "sell_price": 1477.2, "spread_pct": 0.21, "net_profit_usdt": -0.001, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
            "WETH/USDT": {"buy_dex": "PancakeSwap_V3", "sell_dex": "Camelot_V3", "buy_price": 1474.0, "sell_price": 1474.3, "spread_pct": 0.02, "net_profit_usdt": -0.0096, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
            "USDC/USDT": {"buy_dex": "Uniswap_V3", "sell_dex": "PancakeSwap_V3", "buy_price": 1.0001, "sell_price": 1.0036, "spread_pct": 0.35, "net_profit_usdt": 0.0065, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
            "GMX/USDC": {"buy_dex": "DeltaSwap_V2", "sell_dex": "Uniswap_V3", "buy_price": 7.12, "sell_price": 7.12, "spread_pct": 0.0, "net_profit_usdt": -0.0095, "dex_fees_usdt": 0.003, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
            "PENDLE/USDC": {"buy_dex": "Camelot_V3", "sell_dex": "Uniswap_V3", "buy_price": 1.85, "sell_price": 1.8541, "spread_pct": 0.22, "net_profit_usdt": 0.0005, "dex_fees_usdt": 0.0037, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
        }

        def _fake_analyze(**kwargs):
            sym = kwargs.get("symbol")
            self.assertEqual(kwargs.get("chain_id"), 42161)
            self.assertEqual(kwargs.get("trading_mode"), "LIVE")
            self.assertEqual(float(kwargs.get("custom_amount")), 5.0)
            row = sample_map[sym]
            return {"token_pair": sym, "best_route": dict(row, token_pair=sym)}

        try:
            with patch("arbitrage.analyze_market", side_effect=_fake_analyze) as mock_am:
                res1 = self.client.get("/api/live-spreads")
                self.assertEqual(res1.status_code, 200)
                data1 = res1.get_json()
                self.assertTrue(data1["success"])
                self.assertEqual(data1["chain_id"], 42161)
                self.assertEqual(float(data1["trade_amount"]), 5.0)
                self.assertFalse(data1["cached"])
                self.assertEqual(mock_am.call_count, 6)

                rows = {r["pair"]: r for r in data1["rows"]}
                self.assertEqual(set(rows.keys()), set(sample_map.keys()))
                for pair_name, row in rows.items():
                    self.assertIn("route", row)
                    self.assertIn("buy_price", row)
                    self.assertIn("sell_price", row)
                    self.assertIn("spread_pct", row)
                    self.assertIn("net_profit_usdt", row)
                    self.assertIn("break_even_pct", row)
                    self.assertIn("spread_gap_pct", row)
                    self.assertIn("status", row)
                    self.assertIn("->", row["route"])
                    self.assertGreater(row["buy_price"], 0.0)
                    self.assertGreater(row["sell_price"], 0.0)
                    self.assertAlmostEqual(
                        row["spread_gap_pct"],
                        round(row["spread_pct"] - row["break_even_pct"], 4),
                        places=4,
                    )

                self.assertEqual(rows["ARB/USDC"]["status"], "EXECUTE READY")
                self.assertEqual(rows["USDC/USDT"]["status"], "EXECUTE READY")
                self.assertEqual(rows["WETH/USDC"]["status"], "NEAR")
                self.assertEqual(rows["PENDLE/USDC"]["status"], "NEAR")
                self.assertEqual(rows["WETH/USDT"]["status"], "WAITING")
                self.assertEqual(rows["GMX/USDC"]["status"], "WAITING")
                self.assertGreater(rows["ARB/USDC"]["break_even_pct"], 0.0)
                self.assertEqual(data1["best_pair"], "ARB/USDC")
                self.assertTrue(rows["ARB/USDC"]["is_best"])
                self.assertEqual(data1["best_route"]["pair"], "ARB/USDC")

                # Second immediate call hits 4s cache without triggering analyze_market
                res2 = self.client.get("/api/live-spreads")
                self.assertEqual(res2.status_code, 200)
                data2 = res2.get_json()
                self.assertTrue(data2["cached"])
                self.assertEqual(data2["best_pair"], "ARB/USDC")
                self.assertEqual(mock_am.call_count, 6)

            # Verify dashboard HTML has single-source-of-truth Market Prices & Spreads + one single Auto-Best spread chart
            html_res = self.client.get("/")
            self.assertEqual(html_res.status_code, 200)
            html_body = html_res.get_data(as_text=True)
            self.assertIn("liveSpreadsCard", html_body)
            self.assertIn("liveSpreadsTableBody", html_body)
            self.assertIn("liveSpreadsUpdatedAgo", html_body)
            self.assertIn("liveSpreadChartCard", html_body)
            self.assertIn("liveSpreadChartPairSelect", html_body)
            self.assertIn('<option value="AUTO" selected>', html_body)
            self.assertIn("dashActivePairBadge", html_body)
            self.assertIn("liveSpreadChart", html_body)
            self.assertIn("liveSpreadChartThresholdLabel", html_body)
            self.assertIn("1s IST stream", html_body)
            self.assertNotIn("btnHeaderTreasury", html_body)
            self.assertIn("nav-treasury", html_body)
            self.assertEqual(html_body.count("<canvas"), 1)
            self.assertIn("Buy / Sell Price", html_body)
            self.assertIn("Current Spread %", html_body)
            self.assertIn("Required Spread %", html_body)
            self.assertIn("nav-spread-logs", html_body)
            self.assertIn("tab-spread-logs", html_body)
            self.assertIn("spreadLogsTableBody", html_body)
            self.assertNotIn("spreadLogsTotalPermanent", html_body)
            self.assertIn("btnDownloadSpreadLogsCsv", html_body)
            self.assertIn("Time (IST)", html_body)
            self.assertIn("0 / 86,400", html_body)
            self.assertNotIn("ticker-bar", html_body)
            self.assertNotIn("multiPairGrid", html_body)
            self.assertNotIn("dynamicPoolsGrid", html_body)
            self.assertLess(html_body.index('id="liveSpreadsCard"'), html_body.index('id="liveSpreadChartCard"'))
            self.assertLess(html_body.index('id="liveSpreadChartCard"'), html_body.index('class="kpi-grid"'))

            js_res = self.client.get("/static/app.js")
            self.assertEqual(js_res.status_code, 200)
            js_body = js_res.get_data(as_text=True)
            self.assertIn('credentials: "same-origin"', js_body)
            self.assertIn("renderErrorRow", js_body)
            self.assertIn("MAX_SPREAD_HISTORY = 60", js_body)
            self.assertIn("LIVE_SPREADS_POLL_INTERVAL_MS = 3000", js_body)
            self.assertIn("formatTimeIST", js_body)
            self.assertIn("Asia/Kolkata", js_body)
            self.assertIn("Threshold %:", js_body)
            self.assertIn("getLiveSpreadThresholdPct", js_body)
            self.assertIn("updateLiveSpreadChartThresholdLabel", js_body)
            self.assertIn("Profit Target Threshold (${", js_body)
            self.assertIn("syncActivePairIndicators", js_body)
            self.assertIn("AUTO-BEST", js_body)
            self.assertIn("fetchSpreadLogs", js_body)
        finally:
            app_mod._LIVE_SPREADS_CACHE.clear()

    def test_spread_logs_24h_collector_cap_and_api(self):
        """Verify permanent 1s IST retention in SQLite, daily CSV file creation, /api/spread-logs, and export.csv."""
        import app as app_mod
        import database

        self.assertEqual(database.MAX_SPREAD_LOGS_24H, 86400)
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(config, "DATABASE_NAME", os.path.join(tmpdir, "spread_logs_test.db")), \
             patch.object(config, "SPREAD_LOGS_DIR", os.path.join(tmpdir, "logs"), create=True):
            database.create_database()
            database.ensure_spread_logs_table()

            # 1. Sample 1-second tick -> saved permanently in SQLite AND daily logs/spread_logs_YYYY-MM-DD.csv
            sample_map = {
                "ARB/USDC": {"buy_dex": "Camelot_V3", "sell_dex": "Uniswap_V3", "buy_price": 0.2500, "sell_price": 0.2516, "spread_pct": 0.62, "net_profit_usdt": 0.018, "dex_fees_usdt": 0.003, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
                "WETH/USDC": {"buy_dex": "Uniswap_V3", "sell_dex": "Camelot_V3", "buy_price": 3000.0, "sell_price": 3003.0, "spread_pct": 0.10, "net_profit_usdt": -0.005, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
                "WETH/USDT": {"buy_dex": "PancakeSwap_V3", "sell_dex": "Camelot_V3", "buy_price": 3001.0, "sell_price": 3002.0, "spread_pct": 0.03, "net_profit_usdt": -0.008, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
                "USDC/USDT": {"buy_dex": "Uniswap_V3", "sell_dex": "PancakeSwap_V3", "buy_price": 1.0000, "sell_price": 1.0010, "spread_pct": 0.10, "net_profit_usdt": -0.004, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
                "GMX/USDC": {"buy_dex": "Uniswap_V3", "sell_dex": "Camelot_V3", "buy_price": 25.00, "sell_price": 25.02, "spread_pct": 0.08, "net_profit_usdt": -0.006, "dex_fees_usdt": 0.003, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
                "PENDLE/USDC": {"buy_dex": "Camelot_V3", "sell_dex": "Uniswap_V3", "buy_price": 3.50, "sell_price": 3.507, "spread_pct": 0.20, "net_profit_usdt": 0.0005, "dex_fees_usdt": 0.003, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
            }
            with patch("arbitrage.analyze_market", side_effect=lambda **kw: {"token_pair": kw["symbol"], "best_route": dict(sample_map[kw["symbol"]], token_pair=kw["symbol"])}):
                tick = app_mod.collect_max_spread_log_tick(chain_id=42161, trade_amount=5.0)
            self.assertIsNotNone(tick)
            self.assertEqual(tick["pair"], "ARB/USDC")
            self.assertAlmostEqual(tick["max_spread_pct"], 0.62, places=4)
            self.assertRegex(tick["timestamp_ist"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} IST$")
            ist_day = tick["timestamp_ist"][:10]
            daily_csv = os.path.join(tmpdir, "logs", f"spread_logs_{ist_day}.csv")
            self.assertTrue(os.path.isfile(daily_csv))
            csv_lines = open(daily_csv, encoding="utf-8").read().strip().splitlines()
            self.assertEqual(len(csv_lines), 2)
            self.assertIn("timestamp_ist", csv_lines[0])
            self.assertIn("ARB/USDC", csv_lines[1])

            # 2. Insert yesterday (retained within 5-day window), expired (2020-01-01, auto-purged), + 7 today rows
            now_ep = int(time.time())
            yday_ep = now_ep - 86400
            yday_ist = database.format_ist_date(yday_ep)
            database.record_spread_log_24h({
                "timestamp_ist": "2020-01-01 00:00:00 IST",
                "epoch_sec": now_ep - 900000,
                "pair": "WETH/USDC", "buy_dex": "Uniswap_V3", "sell_dex": "PancakeSwap_V3",
                "buy_price": 2000.0, "sell_price": 2020.0, "max_spread_pct": 1.0,
                "required_spread_pct": 0.31, "est_net_usdt": 0.04,
            })
            database.record_spread_log_24h({
                "timestamp_ist": f"{yday_ist} 12:00:00 IST",
                "epoch_sec": yday_ep,
                "pair": "WETH/USDC", "buy_dex": "Uniswap_V3", "sell_dex": "PancakeSwap_V3",
                "buy_price": 2000.0, "sell_price": 2020.0, "max_spread_pct": 1.0,
                "required_spread_pct": 0.31, "est_net_usdt": 0.04,
            })
            for idx in range(7):
                database.record_spread_log_24h({
                    "epoch_sec": now_ep + idx,
                    "pair": "WETH/USDC" if idx % 2 == 0 else "USDC/USDT",
                    "buy_dex": "Uniswap_V3", "sell_dex": "Camelot_V3",
                    "buy_price": 3000.0 + idx, "sell_price": 3006.0 + idx,
                    "max_spread_pct": 0.20 + idx * 0.05,
                    "required_spread_pct": 0.31,
                    "est_net_usdt": -0.002 + idx * 0.002,
                })

            res_all = self.client.get("/api/spread-logs?limit=2&offset=0&pair=ALL")
            self.assertEqual(res_all.status_code, 200)
            d_all = res_all.get_json()
            self.assertTrue(d_all["success"])
            self.assertEqual(d_all["total_count"], 9)  # 2020-01-01 auto-purged; yesterday + 8 today retained
            self.assertEqual(d_all["total_permanent_records"], 9)
            self.assertEqual(d_all["today_count"], 8)
            self.assertEqual(d_all["today_label"], "8 / 86,400 (1 log/sec)")
            self.assertEqual(len(d_all["logs"]), 2)
            self.assertEqual(d_all["peak_pair"], "WETH/USDC")
            self.assertAlmostEqual(d_all["peak_spread_pct"], 1.0, places=4)

            # Pair filter + pagination
            res_pair = self.client.get("/api/spread-logs?limit=10&offset=0&pair=USDC/USDT")
            self.assertEqual(res_pair.status_code, 200)
            d_pair = res_pair.get_json()
            self.assertEqual(d_pair["pair"], "USDC/USDT")
            self.assertTrue(all(r["pair"] == "USDC/USDT" for r in d_pair["logs"]))

            # 3. Verify GET /api/spread-logs/export.csv (5-day all + summary header + peak_status + date filter)
            exp_all = self.client.get("/api/spread-logs/export.csv?date=all")
            self.assertEqual(exp_all.status_code, 200)
            self.assertEqual(exp_all.headers.get("Content-Disposition"), "attachment; filename=arbipulse_spread_logs_all_5d.csv")
            exp_text = exp_all.get_data(as_text=True).strip()
            exp_lines = exp_text.splitlines()
            self.assertEqual(len(exp_lines), 11)  # 1 summary row + 1 header + 9 retained rows
            self.assertTrue(exp_lines[0].startswith("# Summary,"))
            self.assertIn("Peak Spread %: +1.0000%", exp_lines[0])
            self.assertIn("Peak Pair: WETH/USDC", exp_lines[0])
            self.assertIn("Route: Uniswap_V3 -> PancakeSwap_V3", exp_lines[0])
            self.assertIn(f"Peak IST Timestamp: {yday_ist} 12:00:00 IST", exp_lines[0])
            self.assertEqual(
                exp_lines[1],
                "id,timestamp_ist,epoch_sec,pair,buy_dex,sell_dex,buy_price,sell_price,max_spread_pct,required_spread_pct,peak_status,est_net_usdt",
            )
            self.assertTrue(any("TOP_PEAK (12:00:00 IST)" in ln for ln in exp_lines[2:]))
            self.assertTrue(any(",PEAK," in ln for ln in exp_lines[2:]))
            self.assertTrue(any(",NORMAL," in ln for ln in exp_lines[2:]))

            exp_yday = self.client.get(f"/api/spread-logs/export.csv?date={yday_ist}")
            self.assertEqual(exp_yday.status_code, 200)
            self.assertEqual(exp_yday.headers.get("Content-Disposition"), f"attachment; filename=arbipulse_spread_logs_{yday_ist}.csv")
            exp_yday_lines = exp_yday.get_data(as_text=True).strip().splitlines()
            self.assertEqual(len(exp_yday_lines), 3)
            self.assertTrue(exp_yday_lines[0].startswith("# Summary,"))
            self.assertIn("peak_status", exp_yday_lines[1])
            self.assertIn(f"{yday_ist} 12:00:00 IST", exp_yday_lines[2])
            self.assertIn("TOP_PEAK (12:00:00 IST)", exp_yday_lines[2])

            exp_bad = self.client.get("/api/spread-logs/export.csv?date=invalid-date")
            self.assertEqual(exp_bad.status_code, 400)

    def test_auto_best_pair_strictly_ranks_by_highest_net_profit(self):
        """Verify Auto-Best ranks eligible pairs strictly by highest net_profit_usdt (not lowest required_spread_pct or raw spread_pct)."""
        import app as app_mod

        app_mod._LIVE_SPREADS_CACHE.clear()
        # No pair is EXECUTE READY; WETH/USDC has smallest gap to break-even (NEAR, higher spread 0.21%),
        # while USDC/USDT has highest net_profit_usdt (-$0.002 vs -$0.003 ARB/USDC and -$0.004 WETH/USDC).
        # GMX/USDC is ILLIQUID (+2.36% spread but -$0.6924 net). Auto-Best MUST pick USDC/USDT strictly by highest net_profit_usdt.
        near_map = {
            "ARB/USDC": {"buy_dex": "Camelot_V3", "sell_dex": "Uniswap_V3", "buy_price": 0.25, "sell_price": 0.2504, "spread_pct": 0.16, "net_profit_usdt": -0.003, "dex_fees_usdt": 0.003, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
            "WETH/USDC": {"buy_dex": "Uniswap_V3", "sell_dex": "PancakeSwap_V3", "buy_price": 3000.0, "sell_price": 3006.3, "spread_pct": 0.21, "net_profit_usdt": -0.004, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
            "WETH/USDT": {"buy_dex": "Uniswap_V3", "sell_dex": "Camelot_V3", "buy_price": 3000.0, "sell_price": 3000.6, "spread_pct": 0.02, "net_profit_usdt": -0.009, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
            "USDC/USDT": {"buy_dex": "Uniswap_V3", "sell_dex": "PancakeSwap_V3", "buy_price": 1.0000, "sell_price": 1.0003, "spread_pct": 0.03, "net_profit_usdt": -0.002, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
            "GMX/USDC": {"buy_dex": "DeltaSwap_V2", "sell_dex": "Uniswap_V3", "buy_price": 7.00, "sell_price": 7.1652, "spread_pct": 2.36, "net_profit_usdt": -0.6924, "dex_fees_usdt": 0.0155, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
            "PENDLE/USDC": {"buy_dex": "Camelot_V3", "sell_dex": "Uniswap_V3", "buy_price": 3.50, "sell_price": 3.5053, "spread_pct": 0.15, "net_profit_usdt": -0.007, "dex_fees_usdt": 0.003, "gas_cost_usdt": 0.0095, "execution_status": "EXECUTABLE"},
        }
        try:
            with patch("arbitrage.analyze_market", side_effect=lambda **kw: {"token_pair": kw["symbol"], "best_route": dict(near_map[kw["symbol"]], token_pair=kw["symbol"])}):
                res = self.client.get("/api/live-spreads")
            self.assertEqual(res.status_code, 200)
            data = res.get_json()
            rows_by_pair = {r["pair"]: r for r in data["rows"]}
            self.assertEqual(rows_by_pair["GMX/USDC"]["status"], "ILLIQUID")
            self.assertEqual(rows_by_pair["WETH/USDC"]["status"], "NEAR")
            self.assertEqual(data["best_pair"], "USDC/USDT")
            js_body = self.client.get("/static/app.js").get_data(as_text=True)
            self.assertIn("isIlliquid", js_body)
            self.assertIn('"ILLIQUID"', js_body)
            self.assertIn("selectBestPairByNetProfit", js_body)
        finally:
            app_mod._LIVE_SPREADS_CACHE.clear()

    def test_one_second_logger_decoupled_from_slow_rpc_records_consecutive_ticks(self):
        """Start the 1s SQLite logger for >4s alongside a slow (3s) quote refresher and assert exact +1s IST ticks."""
        import app as app_mod
        import database

        def _slow_analyze(**kwargs):
            sym = kwargs.get("symbol")
            time.sleep(2.5)  # Simulate slow multi-second RPC fetch
            return {
                "token_pair": sym,
                "best_route": {
                    "token_pair": sym,
                    "buy_dex": "Uniswap_V3",
                    "sell_dex": "PancakeSwap_V3",
                    "buy_price": 0.2500,
                    "sell_price": 0.2512,
                    "spread_pct": 0.48 if sym == "ARB/USDC" else 0.05,
                    "net_profit_usdt": 0.011 if sym == "ARB/USDC" else -0.008,
                    "dex_fees_usdt": 0.001,
                    "gas_cost_usdt": 0.0095,
                    "execution_status": "EXECUTABLE",
                },
            }

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(config, "DATABASE_NAME", os.path.join(tmpdir, "spread_ticks_test.db")), \
             patch.object(config, "SPREAD_LOGS_DIR", os.path.join(tmpdir, "logs"), create=True):
            database.create_database()
            database.ensure_spread_logs_table()
            app_mod.clear_latest_live_quotes()
            try:
                with patch("arbitrage.analyze_market", side_effect=_slow_analyze):
                    started = app_mod.start_background_spread_collector(with_quote_refresh=True)
                    self.assertTrue(started)
                    time.sleep(4.35)
                    app_mod.stop_background_spread_collector(timeout=3.5)

                res = database.get_spread_logs_24h(limit=50, offset=0, pair="ALL")
                logs = list(reversed(res["logs"]))  # chronological order
                self.assertGreaterEqual(len(logs), 4)
                epochs = [int(r["epoch_sec"]) for r in logs]
                diffs = [epochs[i + 1] - epochs[i] for i in range(len(epochs) - 1)]
                self.assertEqual(diffs, [1] * len(diffs))
                # Cold-start second writes WARMING_UP placeholder, then live max pair once async refresh lands
                self.assertEqual(logs[0]["pair"], "WARMING_UP")
                self.assertTrue(any(r["pair"] == "ARB/USDC" for r in logs))
                for r in logs:
                    self.assertRegex(r["timestamp_ist"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} IST$")
            finally:
                app_mod.stop_background_spread_collector(timeout=2.0)
                app_mod.clear_latest_live_quotes()

    def test_pancakeswap_v3_queries_all_tiers_and_selects_highest_liquidity(self):
        """PancakeSwap V3 WETH/USDC queries [100, 500, 2500, 3000, 10000] and picks the highest-liquidity pool."""
        import dex_engine

        arb = config.CHAIN_REGISTRY[42161]
        pc_cfg = arb["v3_protocols"]["PancakeSwap_V3"]
        self.assertEqual(pc_cfg["reserve_fee_tiers"], [100, 500, 2500, 3000, 10000])

        weth_addr = arb["tokens"]["WETH"]["address"].lower()
        usdc_addr = arb["tokens"]["USDC"]["address"].lower()
        factory_addr = pc_cfg["factory"].lower()
        quoter_addr = pc_cfg["quoter_v2"].lower()
        pools_by_tier = {
            100: "0x1111111111111111111111111111111111110100",
            500: "0x1111111111111111111111111111111111110500",
            2500: "0x1111111111111111111111111111111111112500",
            3000: "0x0000000000000000000000000000000000000000",
            10000: "0x1111111111111111111111111111111111119999",
        }
        liq_by_pool = {
            pools_by_tier[100]: 91_567_902_066_957,
            pools_by_tier[500]: 20_374_635_218_167_370,
            pools_by_tier[2500]: 985_399_089_083,
            pools_by_tier[10000]: 218_296_498_430,
        }
        bal_by_pool = {
            pools_by_tier[100]: (int(97.5 * 1e18), int(5027.0 * 1e6)),
            pools_by_tier[500]: (int(323.45 * 1e18), int(36048.0 * 1e6)),
            pools_by_tier[2500]: (int(0.02 * 1e18), int(27.0 * 1e6)),
            pools_by_tier[10000]: (int(0.05 * 1e18), int(113.0 * 1e6)),
        }
        queried_tiers = set()

        def fake_eth_call(to_addr, calldata, block="latest", chain_id=None):
            t = str(to_addr or "").lower()
            cd = str(calldata or "").lower()
            if t == factory_addr and cd.startswith("0x1698ee82"):
                tier = int(cd[-64:], 16)
                queried_tiers.add(tier)
                return "0x" + pools_by_tier.get(tier, "0x" + "0" * 40)[2:].rjust(64, "0")
            if t in liq_by_pool and cd.startswith("0x1a686502"):
                return "0x" + hex(liq_by_pool[t])[2:].zfill(64)
            if t in (weth_addr, usdc_addr) and cd.startswith("0x70a08231"):
                spender = ("0x" + cd[-40:]).lower()
                b_weth, b_usdc = bal_by_pool.get(spender, (0, 0))
                amt = b_weth if t == weth_addr else b_usdc
                return "0x" + hex(amt)[2:].zfill(64)
            if t == quoter_addr and cd.startswith("0xc6a5026a"):
                fee_val = int(cd[-128:-64], 16)
                tok_in = ("0x" + cd[10:74][-40:]).lower()
                if tok_in == usdc_addr:
                    # Tier 100 quotes slightly more output than tier 500, yet highest liquidity (tier 500) must win
                    weth_out = int((5.0 / (2990.0 if fee_val == 100 else 3000.0)) * 1e18)
                    return "0x" + hex(weth_out)[2:].zfill(64)
                return "0x" + hex(int(4.99 * 1e6))[2:].zfill(64)
            return "0x"

        dex_engine._MISSING_PAIR_CACHE.clear()
        dex_engine._V3_POOL_ADDR_CACHE.clear()
        with patch("dex_engine.eth_call", side_effect=fake_eth_call):
            q = dex_engine.fetch_v3_quote("PancakeSwap_V3", 5.0, "WETH", "USDC", chain_id=42161, trading_mode="LIVE")

        self.assertEqual(queried_tiers, {100, 500, 2500, 3000, 10000})
        self.assertEqual(q["fee_tier_bps"], 500)
        self.assertAlmostEqual(q["fee_pct"], 0.05, places=4)
        self.assertEqual(q["pool_address"].lower(), pools_by_tier[500])
        self.assertAlmostEqual(q["pool_base_reserve"], 323.45, delta=0.1)
        self.assertAlmostEqual(q["pool_quote_reserve"], 36048.0, delta=1.0)
        self.assertFalse(q["is_dynamic_fee"])

    def test_camelot_v3_algebra_pool_by_pair_balances_and_dynamic_fee(self):
        """Camelot V3 uses Algebra poolByPair(), live token balances, and globalState() dynamic fee -> V3 DYNAMIC."""
        import dex_engine

        arb = config.CHAIN_REGISTRY[42161]
        cam_cfg = arb["v3_protocols"]["Camelot_V3"]
        weth_addr = arb["tokens"]["WETH"]["address"].lower()
        usdc_addr = arb["tokens"]["USDC"]["address"].lower()
        factory_addr = cam_cfg["factory"].lower()
        quoter_addr = cam_cfg["quoter_v2"].lower()
        pool_addr = "0xb1026b8e7276e7ac75410f1fcbbe21796e8f7526"

        def fake_eth_call(to_addr, calldata, block="latest", chain_id=None):
            t = str(to_addr or "").lower()
            cd = str(calldata or "").lower()
            if t == factory_addr and cd.startswith("0xd9a641e1"):
                return "0x" + pool_addr[2:].rjust(64, "0")
            if t == pool_addr and cd.startswith("0x1a686502"):
                return "0x" + hex(9_876_543_210_000_000)[2:].zfill(64)
            if t == pool_addr and cd.startswith("0xe76c01e4"):
                # 8-word Algebra globalState: feeZto=150 (0.015%), feeOtz=150 (0.015%)
                words = [2935289917473423634160153, 0, 150, 150, 60011, 150, 150, 1]
                return "0x" + "".join(hex(w)[2:].zfill(64) for w in words)
            if t in (weth_addr, usdc_addr) and cd.startswith("0x70a08231"):
                amt = int(142.5 * 1e18) if t == weth_addr else int(195_000.0 * 1e6)
                return "0x" + hex(amt)[2:].zfill(64)
            if t == quoter_addr and cd.startswith("0x2d9ebd1d"):
                tok_in = ("0x" + cd[10:74][-40:]).lower()
                if tok_in == usdc_addr:
                    return "0x" + hex(int((5.0 / 3000.0) * 1e18))[2:].zfill(64) + hex(300)[2:].zfill(64)
                return "0x" + hex(int(4.99 * 1e6))[2:].zfill(64) + hex(150)[2:].zfill(64)
            return "0x"

        dex_engine._MISSING_PAIR_CACHE.clear()
        dex_engine._V3_POOL_ADDR_CACHE.clear()
        with patch("dex_engine.eth_call", side_effect=fake_eth_call):
            q = dex_engine.fetch_v3_quote("Camelot_V3", 5.0, "WETH", "USDC", chain_id=42161, trading_mode="LIVE")

        self.assertTrue(q["is_dynamic_fee"])
        self.assertEqual(q["fee_label"], "V3 DYNAMIC")
        self.assertEqual(q["fee_tier_bps"], 150)
        self.assertAlmostEqual(q["fee_pct"], 0.015, places=4)
        self.assertEqual(q["pool_address"].lower(), pool_addr)
        self.assertAlmostEqual(q["pool_base_reserve"], 142.5, delta=0.01)
        self.assertAlmostEqual(q["pool_quote_reserve"], 195_000.0, delta=1.0)

    def test_pancakeswap_v2_live_config_fee_bps_and_no_pool_badge(self):
        """Arbitrum PancakeSwap_V2 configures official V2 factory/router with 25 bps (0.25%) and clean NO_POOL fallback."""
        import arbitrage
        import dex_engine

        arb = config.CHAIN_REGISTRY[42161]
        self.assertNotIn("PancakeSwap_V2", arb.get("unavailable_dex_labels") or {})
        self.assertEqual(arb["factories"]["PancakeSwap_V2"], "0x02a84c1b3BBD7401a5f7fa98a384EBC70bB5749E")
        self.assertEqual(arb["routers"]["PancakeSwap_V2"], "0x8cFe327CEc66d1C090Dd72bd0FF11d690C33a2Eb")
        self.assertEqual(config.get_v2_fee_bps("PancakeSwap_V2", chain_id=42161), 25)
        self.assertAlmostEqual(config.get_v2_fee_pct("PancakeSwap_V2", chain_id=42161), 0.25, places=4)

        with patch("dex_engine.get_dex_reserves", return_value={"base_reserve": 500.0, "quote_reserve": 1_500_000.0, "spot_price": 3000.0, "source": "on-chain-rpc"}):
            q_pc2 = dex_engine.get_dex_quote("PancakeSwap_V2", 5.0, "WETH", "USDC", chain_id=42161, trading_mode="LIVE")
        self.assertEqual(q_pc2["fee_tier_bps"], 25)
        self.assertAlmostEqual(q_pc2["fee_pct"], 0.25, places=4)
        self.assertFalse(q_pc2["is_v3"])

        sample_quotes = {
            "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 3000.0, "base_reserve": 3333.0, "quote_reserve": 10_000_000.0, "pool_base_reserve": 400.0, "pool_quote_reserve": 1_200_000.0, "is_v3": True, "fee_pct": 0.05, "fee_tier_bps": 500, "source": "on-chain-rpc"},
            "PancakeSwap_V3": {"dex": "PancakeSwap_V3", "spot_price": 3001.0, "base_reserve": 3332.0, "quote_reserve": 10_000_000.0, "pool_base_reserve": 323.45, "pool_quote_reserve": 36048.0, "is_v3": True, "fee_pct": 0.05, "fee_tier_bps": 500, "source": "on-chain-rpc"},
            "Camelot_V3": {"dex": "Camelot_V3", "spot_price": 3002.0, "base_reserve": 3331.0, "quote_reserve": 10_000_000.0, "pool_base_reserve": 142.5, "pool_quote_reserve": 195_000.0, "is_v3": True, "fee_pct": 0.015, "fee_tier_bps": 150, "is_dynamic_fee": True, "fee_label": "V3 DYNAMIC", "source": "on-chain-rpc"},
        }
        with patch("arbitrage.get_all_dex_quotes", return_value={}):
            dex_prices = arbitrage.enrich_dex_prices_for_chain(
                chain_id=42161,
                active_symbol="WETH/USDC",
                prices={k: v["spot_price"] for k, v in sample_quotes.items()},
                reserves=sample_quotes,
                alt_fetch_amount=5.0,
                trading_mode="LIVE",
            )
        self.assertEqual(dex_prices["PancakeSwap_V2"]["status"], "NO_POOL")
        self.assertEqual(dex_prices["PancakeSwap_V2"]["status_label"], "NO_POOL")
        self.assertEqual(dex_prices["PancakeSwap_V2"]["na_reason"], "")
        self.assertEqual(dex_prices["PancakeSwap_V2"]["fee_tier_bps"], 25)
        self.assertAlmostEqual(dex_prices["PancakeSwap_V2"]["fee_pct"], 0.25, places=4)
        self.assertEqual(dex_prices["Camelot_V3"]["fee_label"], "V3 DYNAMIC")
        self.assertTrue(dex_prices["Camelot_V3"]["is_dynamic_fee"])
        self.assertAlmostEqual(dex_prices["PancakeSwap_V3"]["pool_base_reserve"], 323.45, delta=0.01)

        js_body = self.client.get("/static/app.js").get_data(as_text=True)
        self.assertIn("V3 DYNAMIC", js_body)
        self.assertNotIn("N/A ON ARB", js_body)
        self.assertIn("pool_base_reserve", js_body)

    def test_gmail_smtp_async_notifier_and_test_email_endpoint(self):
        """Non-blocking Gmail SMTP notifier sends IST + Arbiscan alert and /api/notifications/test-email returns delivery/error feedback."""
        from unittest.mock import MagicMock
        import notifier

        tx_hash = "0x" + "d" * 64
        sent_messages = []

        mock_server = MagicMock()
        mock_server.send_message.side_effect = lambda msg: sent_messages.append(msg)
        mock_ssl_cm = MagicMock()
        mock_ssl_cm.__enter__.return_value = mock_server

        # 1. Disabled by default when NOTIFY_EMAIL_ENABLED=false
        with patch.dict(os.environ, {"NOTIFY_EMAIL_ENABLED": "false"}, clear=False):
            t_disabled = notifier.send_trade_email_async({"tx_hash": tx_hash, "net_profit": 0.02})
            self.assertIsNone(t_disabled)

        # 2. Async daemon thread dispatch with mocked smtplib.SMTP_SSL
        env_cfg = {
            "NOTIFY_EMAIL_ENABLED": "true",
            "SMTP_SENDER_EMAIL": "bot@gmail.com",
            "SMTP_APP_PASSWORD": "app-password-16ch",
            "NOTIFY_RECIPIENT_EMAIL": "trader@gmail.com",
        }
        with patch.dict(os.environ, env_cfg, clear=False), \
             patch("notifier.smtplib.SMTP_SSL", return_value=mock_ssl_cm) as smtp_cls:
            t_bg = notifier.send_trade_email_async({
                "status": "CONFIRMED",
                "chain_id": 42161,
                "token_pair": "ARB/USDC",
                "buy_dex": "Uniswap_V3",
                "sell_dex": "PancakeSwap_V3",
                "amount_in": 5.0,
                "spread_pct": 0.45,
                "gas_cost_usdt": 0.0095,
                "net_profit": 0.0125,
                "tx_hash": tx_hash,
            })
            self.assertIsNotNone(t_bg)
            self.assertTrue(t_bg.daemon)
            t_bg.join(timeout=3.0)

        smtp_cls.assert_called_once_with("smtp.gmail.com", 465, timeout=10)
        mock_server.login.assert_called_once_with("bot@gmail.com", "app-password-16ch")
        self.assertEqual(len(sent_messages), 1)
        body = sent_messages[0].get_content()
        self.assertIn("IST", body)
        self.assertIn("ARB/USDC", body)
        self.assertIn("Uniswap_V3 -> PancakeSwap_V3", body)
        self.assertIn("$5.0000 USDT", body)
        self.assertIn("0.4500%", body)
        self.assertIn("$0.0095 USDT", body)
        self.assertIn("+$0.0125 USDT", body)
        self.assertIn(f"https://arbiscan.io/tx/{tx_hash}", body)

        # 3. POST /api/notifications/test-email endpoint (success & missing credential error) & Settings UI button
        sent_messages.clear()
        with patch.dict(os.environ, env_cfg, clear=False), \
             patch("notifier.smtplib.SMTP_SSL", return_value=mock_ssl_cm):
            res_ok = self.client.post("/api/notifications/test-email", json={"chain_id": 42161})
        self.assertEqual(res_ok.status_code, 200)
        ok_data = res_ok.get_json()
        self.assertTrue(ok_data["success"])
        self.assertEqual(ok_data["recipient"], "trader@gmail.com")
        self.assertEqual(len(sent_messages), 1)

        with patch.dict(os.environ, {"SMTP_SENDER_EMAIL": "", "SMTP_APP_PASSWORD": "", "NOTIFY_RECIPIENT_EMAIL": ""}, clear=False):
            res_err = self.client.post("/api/notifications/test-email", json={"chain_id": 42161})
        self.assertEqual(res_err.status_code, 400)
        err_data = res_err.get_json()
        self.assertFalse(err_data["success"])
        self.assertIn("Missing SMTP environment configuration", err_data["message"])

        index_html = self.client.get("/").get_data(as_text=True)
        js_body = self.client.get("/static/app.js").get_data(as_text=True)
        self.assertNotIn('id="btnSendTestEmail"', index_html)
        self.assertNotIn('id="testEmailStatusMsg"', index_html)
        self.assertNotIn("sendTestEmailAlert", js_body)

    def test_execute_arbitrage_triggers_email_notifier_only_in_live_mode(self):
        """execute_arbitrage_trade fires non-blocking send_trade_email_async on live confirmation/failure and skips MOCK."""
        import arbitrage
        import notifier
        from unittest.mock import MagicMock

        sample_route = {
            "buy_dex": "Uniswap_V3",
            "sell_dex": "PancakeSwap_V3",
            "token_pair": "WETH/USDC",
            "chain_id": 42161,
            "buy_price": 3000.0,
            "sell_price": 3020.0,
            "spread_pct": 0.67,
            "max_price_impact_pct": 0.05,
            "execution_status": "EXECUTABLE",
        }
        profit_ok = {
            "is_profitable": True,
            "net_profit_usdt": 0.015,
            "net_profit_pct": 0.30,
            "gross_profit_usdt": 0.025,
            "gas_cost_usdt": 0.010,
            "slippage_cost_usdt": 0.0,
            "weth_out": 0.00166,
            "usdt_out": 5.025,
            "min_usdt_out": 5.001,
            "buy_impact_pct": 0.02,
            "sell_impact_pct": 0.02,
            "is_gas_acceptable": True,
            "max_price_impact_pct": 0.02,
        }
        mock_settings = {
            "chain_id": 42161,
            "trading_mode": "LIVE",
            "emergency_stop": False,
            "live_trading_armed": True,
            "wallet_address": "0x" + "1" * 40,
            "trade_amount": 5.0,
            "max_trade_amount": 20.0,
            "min_profit": 0.005,
            "max_daily_loss": 50.0,
            "max_gas_price_gwei": 5.0,
            "max_price_impact_pct": 1.0,
            "slippage_pct": 0.5,
        }
        exec_ok = {
            "success": True,
            "tx_hash": "0x" + "f" * 64,
            "trade": {
                "tx_hash": "0x" + "f" * 64,
                "chain_id": 42161,
                "buy_dex": "Uniswap_V3",
                "sell_dex": "PancakeSwap_V3",
                "token_pair": "WETH/USDC",
                "amount_in": 5.0,
                "amount_out": 5.025,
                "gross_profit": 0.025,
                "net_profit": 0.015,
                "gas_cost_usdt": 0.010,
            },
        }
        quotes = {
            "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 3000.0, "base_reserve": 100.0, "quote_reserve": 300_000.0, "fee_pct": 0.05},
            "PancakeSwap_V3": {"dex": "PancakeSwap_V3", "spot_price": 3020.0, "base_reserve": 100.0, "quote_reserve": 302_000.0, "fee_pct": 0.05},
        }

        wb_ok = {
            "is_connected": True,
            "wallet_address": "0x" + "1" * 40,
            "total_stable_usdt": 100.0,
            "eth": 0.05,
        }
        gas_ok = {
            "gas_units": 250_000,
            "gas_price_wei": 20_000_000,
            "gas_price_gwei": 0.02,
            "gas_cost_usd": 0.010,
            "l2_gas_cost_usd": 0.009,
            "l1_fee_usd": 0.001,
            "total_gas_cost_usd": 0.010,
            "is_gas_acceptable": True,
        }

        sent_messages = []
        mock_server = MagicMock()
        mock_server.send_message.side_effect = lambda msg: sent_messages.append(msg)
        mock_ssl_cm = MagicMock()
        mock_ssl_cm.__enter__.return_value = mock_server

        env_cfg = {
            "NOTIFY_EMAIL_ENABLED": "true",
            "SMTP_SENDER_EMAIL": "bot@gmail.com",
            "SMTP_APP_PASSWORD": "app-password-16ch",
            "NOTIFY_RECIPIENT_EMAIL": "trader@gmail.com",
        }
        orig_async = notifier.send_trade_email_async
        spawned_threads = []

        def _spy_send_async(*args, **kwargs):
            t = orig_async(*args, **kwargs)
            if t is not None:
                spawned_threads.append(t)
            return t

        with patch.dict(os.environ, env_cfg, clear=False), \
             patch("notifier.smtplib.SMTP_SSL", return_value=mock_ssl_cm) as smtp_cls, \
             patch("arbitrage.config.TRADING_MODE", "LIVE"), \
             patch("arbitrage.config.EMERGENCY_STOP", False), \
             patch("arbitrage.load_all_bot_settings", return_value=mock_settings), \
             patch("arbitrage.daily_loss_limit_reached", return_value=False), \
             patch("wallet_manager.get_wallet_balances", return_value=wb_ok), \
             patch("arbitrage.get_all_dex_quotes", return_value=quotes), \
             patch("dex_engine.estimate_arbitrage_gas_cost_usd", return_value=gas_ok), \
             patch("arbitrage._calculate_net_profit", return_value=profit_ok), \
             patch("arbitrage.resolve_user_contract_address", return_value="0x" + "2" * 40), \
             patch("arbitrage.config.PRIVATE_KEY", "0x" + "9" * 64), \
             patch("arbitrage.execute_atomic_trade", return_value=exec_ok), \
             patch("arbitrage.save_trade"), \
             patch("arbitrage.send_trade_email_async", side_effect=_spy_send_async) as mock_notify:
            res = arbitrage.execute_real_trade(sample_route, is_manual=True, user_id=1)
            for t in spawned_threads:
                t.join(timeout=3.0)

        self.assertTrue(res["success"], res)
        mock_notify.assert_called_once()
        notified = mock_notify.call_args[0][0]
        self.assertEqual(notified["tx_hash"], "0x" + "f" * 64)
        self.assertAlmostEqual(notified["spread_pct"], 0.67, places=2)
        self.assertAlmostEqual(notified["net_profit"], 0.015, places=4)
        smtp_cls.assert_called_once_with("smtp.gmail.com", 465, timeout=10)
        mock_server.login.assert_called_once_with("bot@gmail.com", "app-password-16ch")
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("0x" + "f" * 64, sent_messages[0].get_content())

        # In MOCK mode, send_trade_email_async and smtplib.SMTP_SSL must NOT fire
        sent_messages.clear()
        mock_settings_mock = {**mock_settings, "trading_mode": "MOCK"}
        with patch.dict(os.environ, env_cfg, clear=False), \
             patch("notifier.smtplib.SMTP_SSL", return_value=mock_ssl_cm) as smtp_cls_mock, \
             patch("arbitrage.config.TRADING_MODE", "MOCK"), \
             patch("arbitrage.config.EMERGENCY_STOP", False), \
             patch("arbitrage.load_all_bot_settings", return_value=mock_settings_mock), \
             patch("arbitrage.daily_loss_limit_reached", return_value=False), \
             patch("arbitrage.get_all_dex_quotes", return_value=quotes), \
             patch("dex_engine.estimate_arbitrage_gas_cost_usd", return_value=gas_ok), \
             patch("arbitrage._calculate_net_profit", return_value=profit_ok), \
             patch("arbitrage.execute_atomic_trade", return_value=exec_ok), \
             patch("arbitrage.save_trade"), \
             patch("arbitrage.send_trade_email_async", side_effect=_spy_send_async) as mock_notify_mock:
            res_mock = arbitrage.execute_real_trade(sample_route, is_manual=True, user_id=1)
        self.assertTrue(res_mock["success"], res_mock)
        mock_notify_mock.assert_not_called()
        smtp_cls_mock.assert_not_called()
        self.assertEqual(len(sent_messages), 0)

    def test_spread_logs_peak_highlighting_summary_chip_and_peaks_only_filter(self):
        """24/7 Spread Logs highlights peak/threshold rows, renders Peak Summary chip, and filters via peaks_only."""
        import database

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(config, "DATABASE_NAME", os.path.join(tmpdir, "peak_logs.db")):
            database.create_database()
            database.ensure_spread_logs_table()
            base_epoch = int(time.time())
            today_str = database.format_ist_date(base_epoch)
            database.record_spread_log_24h({
                "timestamp_ist": f"{today_str} 14:30:01 IST",
                "epoch_sec": base_epoch,
                "pair": "WETH/USDC",
                "buy_dex": "Uniswap_V3",
                "sell_dex": "Camelot_V3",
                "buy_price": 3000.0,
                "sell_price": 3001.2,
                "max_spread_pct": 0.04,
                "required_spread_pct": 0.25,
                "est_net_usdt": -0.008,
            })
            database.record_spread_log_24h({
                "timestamp_ist": f"{today_str} 14:30:02 IST",
                "epoch_sec": base_epoch + 1,
                "pair": "ARB/USDC",
                "buy_dex": "Camelot_V3",
                "sell_dex": "PancakeSwap_V3",
                "buy_price": 0.2500,
                "sell_price": 0.2512,
                "max_spread_pct": 0.48,
                "required_spread_pct": 0.25,
                "est_net_usdt": 0.0115,
            })
            database.record_spread_log_24h({
                "timestamp_ist": f"{today_str} 14:30:03 IST",
                "epoch_sec": base_epoch + 2,
                "pair": "USDC/USDT",
                "buy_dex": "Uniswap_V3",
                "sell_dex": "PancakeSwap_V3",
                "buy_price": 1.0000,
                "sell_price": 1.0029,
                "max_spread_pct": 0.29,
                "required_spread_pct": 0.25,
                "est_net_usdt": 0.0020,
            })

            res_all = self.client.get("/api/spread-logs?limit=50&offset=0&pair=ALL")
            self.assertEqual(res_all.status_code, 200)
            d_all = res_all.get_json()
            self.assertEqual(d_all["filtered_count"], 3)
            self.assertEqual(d_all["peak_pair"], "ARB/USDC")
            self.assertAlmostEqual(d_all["peak_spread_pct"], 0.48, places=4)
            self.assertAlmostEqual(d_all["peak_net_usdt"], 0.0115, places=4)
            self.assertEqual(d_all["peak_buy_dex"], "Camelot_V3")
            self.assertEqual(d_all["peak_sell_dex"], "PancakeSwap_V3")
            self.assertEqual(d_all["peak_timestamp_ist"], f"{today_str} 14:30:02 IST")

            res_peaks = self.client.get("/api/spread-logs?limit=50&offset=0&pair=ALL&peaks_only=true")
            self.assertEqual(res_peaks.status_code, 200)
            data_peaks = res_peaks.get_json()
            self.assertTrue(data_peaks["peaks_only"])
            self.assertEqual(data_peaks["filtered_count"], 2)
            peak_pairs = [r["pair"] for r in data_peaks["logs"]]
            self.assertEqual(peak_pairs, ["USDC/USDT", "ARB/USDC"])

            # Insert a threshold-crossing negative-net row to prove positive_only / min_net=0 strictly filters est_net_usdt > 0
            database.record_spread_log_24h({
                "timestamp_ist": f"{today_str} 14:30:04 IST",
                "epoch_sec": base_epoch + 3,
                "pair": "GMX/USDC",
                "buy_dex": "DeltaSwap_V2",
                "sell_dex": "Uniswap_V3",
                "buy_price": 7.00,
                "sell_price": 7.03,
                "max_spread_pct": 0.42,
                "required_spread_pct": 0.25,
                "est_net_usdt": -0.0500,
            })

            res_pos = self.client.get(f"/api/spread-logs?limit=50&offset=0&pair=ALL&date={today_str}&positive_only=1")
            self.assertEqual(res_pos.status_code, 200)
            d_pos = res_pos.get_json()
            self.assertTrue(d_pos["positive_only"])
            self.assertEqual(d_pos["filtered_count"], 2)
            self.assertEqual(d_pos["positive_count"], 2)
            self.assertAlmostEqual(d_pos["best_positive_net_usdt"], 0.0115, places=4)
            self.assertTrue(all(float(r["est_net_usdt"]) > 0.0 for r in d_pos["logs"]))
            self.assertEqual([r["pair"] for r in d_pos["logs"]], ["USDC/USDT", "ARB/USDC"])
            self.assertEqual(d_pos["daily_buckets"][0]["positive_count"], 2)
            self.assertAlmostEqual(d_pos["daily_buckets"][0]["best_positive_net_usdt"], 0.0115, places=4)
            self.assertAlmostEqual(d_pos["daily_buckets"][0]["peak_required_spread_pct"], 0.25, places=4)

            res_min0 = self.client.get(f"/api/spread-logs?limit=50&offset=0&pair=ARB/USDC&date={today_str}&min_net=0")
            self.assertEqual(res_min0.status_code, 200)
            d_min0 = res_min0.get_json()
            self.assertTrue(d_min0["positive_only"])
            self.assertEqual(d_min0["filtered_count"], 1)
            self.assertEqual(d_min0["logs"][0]["pair"], "ARB/USDC")

            csv_pos = self.client.get(f"/api/spread-logs/export.csv?date={today_str}&pair=ALL&positive_only=true")
            self.assertEqual(csv_pos.status_code, 200)
            csv_lines = csv_pos.get_data(as_text=True).strip().splitlines()
            self.assertEqual(len(csv_lines), 4)  # summary + header + 2 positive rows
            self.assertNotIn("GMX/USDC", "\n".join(csv_lines))

        index_html = self.client.get("/").get_data(as_text=True)
        css_body = self.client.get("/static/style.css").get_data(as_text=True)
        js_body = self.client.get("/static/app.js").get_data(as_text=True)
        self.assertIn('id="spreadLogsPeakSummaryChip"', index_html)
        self.assertIn('id="btnTogglePeaksOnly"', index_html)
        self.assertIn('id="btnTogglePositiveNetOnly"', index_html)
        self.assertIn("app.js?v=4.71", index_html)
        self.assertIn(".peak-spread-row", css_body)
        self.assertIn(".peak-badge", css_body)
        self.assertIn(".btn-positive-toggle.active", css_body)
        self.assertIn("toggleSpreadLogsPeaksOnly", js_body)
        self.assertIn("toggleSpreadLogsPositiveOnly", js_body)
        self.assertIn("positive_only=", js_body)
        self.assertIn("peak-spread-row", js_body)
        self.assertIn('<span class="peak-badge">PEAK</span>', js_body)

    def test_spread_logs_peaks_only_ignores_warming_up_placeholder(self):
        """Peaks Only on a date with WARMING_UP rows must select the real peak row instead of WARMING_UP."""
        import database as db_mod

        conn = db_mod.get_connection()
        try:
            db_mod.ensure_spread_logs_table(conn)
            cur = conn.cursor()
            cur.execute("DELETE FROM spread_logs_24h WHERE ist_date = '2026-12-26'")
            cur.execute(
                """
                INSERT INTO spread_logs_24h
                (timestamp_ist, ist_date, epoch_sec, pair, buy_dex, sell_dex,
                 buy_price, sell_price, max_spread_pct, required_spread_pct, est_net_usdt)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("2026-12-26 05:30:01 IST", "2026-12-26", 1798243801,
                 "WARMING_UP", "WARMING_UP", "WARMING_UP", 0.0, 0.0, 0.0, 0.0, 0.0),
            )
            cur.execute(
                """
                INSERT INTO spread_logs_24h
                (timestamp_ist, ist_date, epoch_sec, pair, buy_dex, sell_dex,
                 buy_price, sell_price, max_spread_pct, required_spread_pct, est_net_usdt)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("2026-12-26 05:35:00 IST", "2026-12-26", 1798244100,
                 "WETH/USDC", "Uniswap_V3", "Camelot_V3", 3000.0, 3001.5, 0.05, 0.11, -0.015),
            )
            conn.commit()
        finally:
            conn.close()

        res = self.client.get("/api/spread-logs?date=2026-12-26&peaks_only=true&limit=200&offset=0")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["peak_pair"], "WETH/USDC")
        self.assertEqual(data["filtered_count"], 1)
        self.assertEqual(len(data["logs"]), 1)
        self.assertEqual(data["logs"][0]["pair"], "WETH/USDC")

    def test_spread_logs_peaks_only_returns_hourly_peaks_paginated(self):
        """Peaks Only returns one peak per IST hour (excluding WARMING_UP), accurate filtered_count, and keeps overall peak summary."""
        import database as db_mod

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(config, "DATABASE_NAME", os.path.join(tmpdir, "hourly_peaks.db")):
            db_mod.create_database()
            db_mod.ensure_spread_logs_table()
            now_ep = int(time.time())
            today_str = db_mod.format_ist_date(now_ep)
            today_ist_midnight = ((now_ep + 19800) // 86400) * 86400 - 19800
            h10 = today_ist_midnight + 10 * 3600
            h11 = h10 + 3600
            h12 = h10 + 7200
            rows = [
                (f"{today_str} 10:01:00 IST", today_str, h10 + 60, "WARMING_UP", "WARMING_UP", "WARMING_UP", 0.0, 0.0, 0.0, 0.0, 0.0),
                (f"{today_str} 10:05:00 IST", today_str, h10 + 300, "WETH/USDC", "Uniswap_V3", "Camelot_V3", 3000.0, 3001.0, 0.033, 0.11, -0.020),
                (f"{today_str} 10:15:00 IST", today_str, h10 + 900, "ARB/USDC", "Uniswap_V3", "PancakeSwap_V3", 0.50, 0.5005, 0.100, 0.15, -0.010),
                (f"{today_str} 11:05:00 IST", today_str, h11 + 300, "WETH/USDT", "Uniswap_V3", "SushiSwap_V3", 3000.0, 3002.0, 0.067, 0.12, -0.012),
                (f"{today_str} 12:05:00 IST", today_str, h12 + 300, "USDC/USDT", "Camelot_V3", "Uniswap_V3", 1.000, 1.0008, 0.080, 0.10, -0.004),
            ]
            for ts, dt, ep, pair, bd, sd, bp, sp, ms, rs, net in rows:
                db_mod.record_spread_log_24h({
                    "timestamp_ist": ts, "ist_date": dt, "epoch_sec": ep,
                    "pair": pair, "buy_dex": bd, "sell_dex": sd,
                    "buy_price": bp, "sell_price": sp,
                    "max_spread_pct": ms, "required_spread_pct": rs, "est_net_usdt": net,
                })

            p1 = db_mod.get_spread_logs_24h(limit=2, offset=0, pair="ALL", peaks_only=True, ist_date=today_str)
            self.assertEqual(p1["filtered_count"], 3)
            self.assertEqual(len(p1["logs"]), 2)
            self.assertEqual([r["pair"] for r in p1["logs"]], ["USDC/USDT", "WETH/USDT"])
            # Overall single best peak summary unchanged
            self.assertEqual(p1["peak_pair"], "USDC/USDT")
            self.assertAlmostEqual(p1["peak_net_usdt"], -0.004, places=4)

            p2 = db_mod.get_spread_logs_24h(limit=2, offset=2, pair="ALL", peaks_only=True, ist_date=today_str)
            self.assertEqual(p2["filtered_count"], 3)
            self.assertEqual(len(p2["logs"]), 1)
            self.assertEqual(p2["logs"][0]["pair"], "ARB/USDC")

    def test_spread_logs_rank_and_highlight_by_highest_est_net_usdt(self):
        """24/7 Spread Logs logs and highlights highest est_net_usdt rather than highest raw max_spread_pct."""
        import app as app_mod
        import database

        picked = app_mod.update_latest_live_quotes(
            [
                {
                    "pair": "PENDLE/USDC",
                    "route": "Uniswap_V3 -> PancakeSwap_V3",
                    "buy_dex": "Uniswap_V3",
                    "sell_dex": "PancakeSwap_V3",
                    "buy_price": 2.00,
                    "sell_price": 2.016,
                    "spread_pct": 0.80,
                    "break_even_pct": 0.95,
                    "net_profit_usdt": -0.0400,
                },
                {
                    "pair": "ARB/USDC",
                    "route": "Camelot_V3 -> Uniswap_V3",
                    "buy_dex": "Camelot_V3",
                    "sell_dex": "Uniswap_V3",
                    "buy_price": 0.50,
                    "sell_price": 0.50125,
                    "spread_pct": 0.25,
                    "break_even_pct": 0.20,
                    "net_profit_usdt": 0.0150,
                },
            ],
            chain_id=42161,
            trade_amount=5.0,
            low_fee_v3_only=True,
        )
        self.assertIsNotNone(picked)
        self.assertEqual(picked["pair"], "ARB/USDC")
        self.assertAlmostEqual(float(picked["net_profit_usdt"]), 0.0150, places=4)

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(config, "DATABASE_NAME", os.path.join(tmpdir, "net_rank.db")):
            database.create_database()
            database.ensure_spread_logs_table()
            base_ep = int(time.time())
            today_str = database.format_ist_date(base_ep)
            database.record_spread_log_24h({
                "timestamp_ist": f"{today_str} 12:00:01 IST",
                "epoch_sec": base_ep,
                "pair": "PENDLE/USDC",
                "buy_dex": "Uniswap_V3",
                "sell_dex": "PancakeSwap_V3",
                "buy_price": 2.00,
                "sell_price": 2.016,
                "max_spread_pct": 0.80,
                "required_spread_pct": 0.95,
                "est_net_usdt": -0.0400,
            })
            database.record_spread_log_24h({
                "timestamp_ist": f"{today_str} 12:00:02 IST",
                "epoch_sec": base_ep + 1,
                "pair": "ARB/USDC",
                "buy_dex": "Camelot_V3",
                "sell_dex": "Uniswap_V3",
                "buy_price": 0.50,
                "sell_price": 0.50125,
                "max_spread_pct": 0.25,
                "required_spread_pct": 0.20,
                "est_net_usdt": 0.0150,
            })
            res = database.get_spread_logs_24h(limit=50, offset=0, pair="ALL", ist_date=today_str)
            self.assertEqual(res["peak_pair"], "ARB/USDC")
            self.assertAlmostEqual(res["peak_net_usdt"], 0.0150, places=4)
            self.assertEqual(res["daily_buckets"][0]["peak_pair"], "ARB/USDC")
            self.assertAlmostEqual(res["daily_buckets"][0]["peak_spread_pct"], 0.25, places=4)
            self.assertAlmostEqual(res["daily_buckets"][0]["peak_required_spread_pct"], 0.20, places=4)

    def test_five_day_ist_retention_per_day_86400_cap_and_csv_download(self):
        """Verify 86,400/day cap, 5-day IST auto-cleanup (day 6+ purged), daily_buckets summary, and per-day CSV download."""
        import database

        self.assertEqual(database.SPREAD_LOG_MAX_PER_DAY, 86400)
        self.assertEqual(database.SPREAD_LOG_RETENTION_DAYS, 5)

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(config, "DATABASE_NAME", os.path.join(tmpdir, "retention_5d.db")), \
             patch.object(config, "SPREAD_LOGS_DIR", os.path.join(tmpdir, "logs"), create=True):
            database.create_database()
            database.ensure_spread_logs_table()
            os.makedirs(config.SPREAD_LOGS_DIR, exist_ok=True)

            base_ep = int(time.time())
            days = [database.format_ist_date(base_ep - i * 86400) for i in range(7)]  # d[0]=today .. d[6]=6 days ago
            stale_csv = os.path.join(config.SPREAD_LOGS_DIR, f"spread_logs_{days[5]}.csv")
            keep_csv = os.path.join(config.SPREAD_LOGS_DIR, f"spread_logs_{days[4]}.csv")
            open(stale_csv, "w", encoding="utf-8").write("id,timestamp_ist\n")
            open(keep_csv, "w", encoding="utf-8").write("id,timestamp_ist\n")

            # Insert rows spanning 7 IST days (days[5] and days[6] must be auto-deleted; days[0..4] preserved)
            for idx, d_str in enumerate(days):
                database.record_spread_log_24h({
                    "timestamp_ist": f"{d_str} 10:00:0{idx} IST",
                    "epoch_sec": base_ep - idx * 86400,
                    "pair": "ARB/USDC" if idx == 2 else "WETH/USDC",
                    "buy_dex": "Uniswap_V3",
                    "sell_dex": "PancakeSwap_V3",
                    "buy_price": 3000.0 + idx,
                    "sell_price": 3005.0 + idx,
                    "max_spread_pct": 0.10 + idx * 0.05,
                    "required_spread_pct": 0.31,
                    "est_net_usdt": -0.004,
                })

            # Also test per-day cap enforcement on today (cap=4 -> inserts 6 rows for today, keeps newest 4 for today without deleting days[1..4])
            for j in range(5):
                database.record_spread_log_24h(
                    {
                        "timestamp_ist": f"{days[0]} 11:00:0{j} IST",
                        "epoch_sec": base_ep + j + 1,
                        "pair": "USDC/USDT",
                        "buy_dex": "Uniswap_V3",
                        "sell_dex": "Camelot_V3",
                        "buy_price": 1.0000,
                        "sell_price": 1.0010 + j * 0.0002,
                        "max_spread_pct": 0.12 + j * 0.02,
                        "required_spread_pct": 0.25,
                        "est_net_usdt": -0.003,
                    },
                    max_rows=4,
                )

            buckets = database.get_spread_log_days_summary(retention_days=5)
            bucket_dates = [b["ist_date"] for b in buckets]
            self.assertEqual(bucket_dates, days[:5])  # Exactly the 5 recent IST days; days[5] & days[6] deleted
            self.assertFalse(os.path.exists(stale_csv))
            self.assertTrue(os.path.exists(keep_csv))

            today_bucket = buckets[0]
            self.assertTrue(today_bucket["is_today"])
            self.assertEqual(today_bucket["total_logs"], 4)  # Capped cleanly at max_rows=4
            self.assertEqual(today_bucket["max_logs"], 86400)
            self.assertEqual(buckets[2]["peak_pair"], "ARB/USDC")

            # Verify GET /api/spread-logs returns daily_buckets and filters cleanly by ?date=YYYY-MM-DD
            res_api = self.client.get(f"/api/spread-logs?limit=50&offset=0&pair=ALL&date={days[2]}")
            self.assertEqual(res_api.status_code, 200)
            api_d = res_api.get_json()
            self.assertEqual(api_d["ist_date"], days[2])
            self.assertEqual(api_d["retention_days"], 5)
            self.assertEqual(len(api_d["daily_buckets"]), 5)
            self.assertEqual(api_d["filtered_count"], 1)
            self.assertEqual(api_d["logs"][0]["pair"], "ARB/USDC")

            # Verify per-day CSV download endpoint & filename (?date=YYYY-MM-DD and alias /api/spread-logs/download)
            dl_day = self.client.get(f"/api/spread-logs/download?date={days[2]}")
            self.assertEqual(dl_day.status_code, 200)
            self.assertEqual(dl_day.headers.get("Content-Disposition"), f"attachment; filename=arbipulse_spread_logs_{days[2]}.csv")
            dl_lines = dl_day.get_data(as_text=True).strip().splitlines()
            self.assertEqual(len(dl_lines), 3)
            self.assertTrue(dl_lines[0].startswith("# Summary,"))
            self.assertIn("peak_status", dl_lines[1])
            self.assertIn(days[2], dl_lines[2])
            self.assertIn("ARB/USDC", dl_lines[2])
            self.assertIn("TOP_PEAK (10:00:02 IST)", dl_lines[2])

            dl_all = self.client.get("/api/spread-logs/export.csv")
            self.assertEqual(dl_all.status_code, 200)
            self.assertEqual(dl_all.headers.get("Content-Disposition"), "attachment; filename=arbipulse_spread_logs_all_5d.csv")

        index_html = self.client.get("/").get_data(as_text=True)
        js_body = self.client.get("/static/app.js").get_data(as_text=True)
        self.assertIn('id="spreadLogs5DayBar"', index_html)
        self.assertNotIn("spreadLogsRetentionNote", index_html)
        self.assertIn("renderSpreadLogsDailyBar", js_body)
        self.assertIn("arbipulse_spread_logs_${targetDate}.csv", js_body)

    def test_settings_reveal_requires_valid_password_and_returns_single_field(self):
        """POST /api/settings/reveal rejects wrong password, blocks unallowlisted fields, and reveals only the requested field."""
        import auth as auth_mod
        import database as db_mod

        user_id = 2
        known_pw = "RevealTest!987654321"
        conn = db_mod.get_connection()
        orig_pw_row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
        orig_pw_hash = orig_pw_row[0] if orig_pw_row else None
        orig_settings = db_mod.load_all_bot_settings(user_id=user_id)
        try:
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (auth_mod.hash_password(known_pw), user_id))
            conn.commit()

            self.client.post("/api/settings", json={
                "rpc_url": "https://arb-mainnet.example/secret-key-123",
                "wallet_address": "0x36df1234567890abcdef1234567890abcdef195c",
            })

            # 1. Wrong password must return 401 and not leak any value
            bad_res = self.client.post("/api/settings/reveal", json={"field": "rpc_url", "password": "wrong-password"})
            self.assertEqual(bad_res.status_code, 401)
            bad_json = bad_res.get_json()
            self.assertFalse(bad_json["success"])
            self.assertNotIn("value", bad_json)

            # 2. Unallowlisted / private_key field must return 400 even with valid password
            pk_res = self.client.post("/api/settings/reveal", json={"field": "private_key", "password": known_pw})
            self.assertEqual(pk_res.status_code, 400)
            self.assertFalse(pk_res.get_json()["success"])

            # 3. Valid password returns only the single requested field
            ok_res = self.client.post("/api/settings/reveal", json={"field": "rpc_url", "password": known_pw})
            self.assertEqual(ok_res.status_code, 200)
            ok_json = ok_res.get_json()
            self.assertTrue(ok_json["success"])
            self.assertEqual(ok_json["field"], "rpc_url")
            self.assertEqual(ok_json["value"], "https://arb-mainnet.example/secret-key-123")
            self.assertNotIn("wallet_address", ok_json)
        finally:
            if orig_pw_hash is not None:
                conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (orig_pw_hash, user_id))
                conn.commit()
            conn.close()
            db_mod.save_bot_setting("rpc_url", orig_settings.get("rpc_url", ""), user_id=user_id)
            db_mod.save_bot_setting("wallet_address", orig_settings.get("wallet_address", ""), user_id=user_id)

    def test_arbitrage_execute_route_sync_breakdown_and_bypass_guard(self):
        """Verify /api/arbitrage/execute honors route overrides, aligns gas/net math, returns breakdown on skip, and respects force_execute."""
        from unittest.mock import MagicMock

        mock_quotes = {
            "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 3000.0, "base_reserve": 500.0, "quote_reserve": 1_500_000.0, "fee_pct": 0.05},
            "PancakeSwap_V3": {"dex": "PancakeSwap_V3", "spot_price": 3001.0, "base_reserve": 500.0, "quote_reserve": 1_500_500.0, "fee_pct": 0.05},
        }
        gas_mock = {
            "gas_units": 250_000,
            "gas_price_wei": 20_000_000,
            "gas_price_gwei": 0.02,
            "gas_cost_usd": 0.015,
            "l2_gas_cost_usd": 0.015,
            "l1_fee_usd": 0.001,
            "total_gas_cost_usd": 0.016,
            "is_gas_acceptable": True,
        }
        fake_market = {
            "success": True,
            "arbitrage_available": True,
            "chain_id": 42161,
            "token_pair": "ARB/USDC",
            "buy_dex": "Camelot_V3",
            "sell_dex": "Uniswap_V3",
            "best_route": {
                "token_pair": "ARB/USDC",
                "chain_id": 42161,
                "buy_dex": "Camelot_V3",
                "sell_dex": "Uniswap_V3",
                "amount_in": 5.0,
                "is_profitable": False,
                "net_profit_usdt": -0.0088,
            },
            "opportunities": [],
        }
        exec_ok = {
            "success": True,
            "tx_hash": "0x" + "1" * 64,
            "trade": {
                "tx_hash": "0x" + "1" * 64,
                "chain_id": 42161,
                "buy_dex": "Uniswap_V3",
                "sell_dex": "PancakeSwap_V3",
                "token_pair": "WETH/USDC",
                "amount_in": 5.0,
                "amount_out": 4.985,
                "gross_profit": -0.015,
                "net_profit": -0.030,
                "gas_cost_usdt": 0.015,
            },
        }

        database.save_bot_setting("chain_id", 42161, user_id=2)
        database.save_bot_setting("trading_mode", "MOCK", user_id=2)
        database.save_bot_setting("emergency_stop", False, user_id=2)

        with patch("app.analyze_market", return_value=fake_market), \
             patch("arbitrage.get_all_dex_quotes", return_value=mock_quotes), \
             patch("dex_engine.estimate_arbitrage_gas_cost_usd", return_value=gas_mock), \
             patch("arbitrage.execute_atomic_trade", return_value=exec_ok) as mock_exec, \
             patch("arbitrage.save_trade"):
            # 1. Without force_execute -> blocked by Profit Guard with full breakdown + user DEX override respected
            res_skip = self.client.post("/api/arbitrage/execute", json={
                "pair": "WETH/USDC",
                "buy_dex": "Uniswap_V3",
                "sell_dex": "PancakeSwap_V3",
                "amount_usdt": 5.0,
                "slippage_pct": 0.75,
                "chain_id": 42161,
                "force_execute": False,
            })
            self.assertEqual(res_skip.status_code, 400)
            d_skip = res_skip.get_json()
            self.assertFalse(d_skip["success"])
            self.assertEqual(d_skip["status"], "TRADE SKIPPED")
            self.assertIn("Uniswap_V3", str(d_skip.get("route", "")))
            self.assertIn("PancakeSwap_V3", str(d_skip.get("route", "")))
            self.assertIn("gross_return_usdt", d_skip)
            self.assertIn("gas_cost_usdt", d_skip)
            self.assertIn("slippage_buffer_usdt", d_skip)
            self.assertAlmostEqual(float(d_skip["slippage_pct"]), 0.75, places=2)
            self.assertLess(float(d_skip["net_profit_usdt"]), 0.0)
            mock_exec.assert_not_called()

            # 2. With force_execute=True -> bypasses Profit Guard cleanly and passes exact override route + slippage
            res_force = self.client.post("/api/arbitrage/execute", json={
                "pair": "WETH/USDC",
                "buy_dex": "Uniswap_V3",
                "sell_dex": "PancakeSwap_V3",
                "amount_usdt": 5.0,
                "slippage_pct": 0.75,
                "chain_id": 42161,
                "force_execute": True,
            })
            self.assertEqual(res_force.status_code, 200)
            d_force = res_force.get_json()
            self.assertTrue(d_force["success"], d_force)
            mock_exec.assert_called_once()
            exec_route_arg = mock_exec.call_args[0][0]
            self.assertEqual(exec_route_arg["token_pair"], "WETH/USDC")
            self.assertEqual(exec_route_arg["buy_dex"], "Uniswap_V3")
            self.assertEqual(exec_route_arg["sell_dex"], "PancakeSwap_V3")
            self.assertTrue(exec_route_arg["force_execute"])
            self.assertAlmostEqual(float(exec_route_arg["slippage_pct"]), 0.75, places=2)

        html_body = self.client.get("/").get_data(as_text=True)
        js_body = self.client.get("/static/app.js").get_data(as_text=True)
        self.assertIn('id="chkBypassProfitGuard"', html_body)
        self.assertIn("Bypass Profit Guard (Test Live Execution)", html_body)
        self.assertNotIn('id="chkBypassProfitGuard" checked', html_body)
        self.assertIn("/api/arbitrage/execute", js_body)
        self.assertIn("Slippage Buffer", js_body)
        self.assertIn("Profit Breakdown", js_body)

    def test_auto_trader_wallet_clamping_profit_threshold_and_status_endpoints(self):
        """Auto-Trader clamps oversized trade_amount to wallet balance, executes +$0.0061 (>= 0.005), and exposes reasons via /api/status."""
        import app as app_mod

        uid = 2
        database.save_bot_setting("chain_id", 42161, user_id=uid)
        database.save_bot_setting("auto_trade", True, user_id=uid)
        database.save_bot_setting("trading_mode", "LIVE", user_id=uid)
        database.save_bot_setting("live_trading_armed", True, user_id=uid)
        database.save_bot_setting("emergency_stop", False, user_id=uid)
        database.save_bot_setting("trade_amount", 50.0, user_id=uid)
        database.save_bot_setting("max_trade_amount", 20.0, user_id=uid)
        database.save_bot_setting("min_profit", 0.005, user_id=uid)
        database.save_bot_setting("wallet_address", "0x" + "1" * 40, user_id=uid)

        # 1. Toggle Auto-Trade ON via POST /api/auto-trade
        res_toggle = self.client.post("/api/auto-trade", json={"enabled": True})
        self.assertEqual(res_toggle.status_code, 200)
        d_toggle = res_toggle.get_json()
        self.assertTrue(d_toggle["auto_trade"])
        self.assertIn("auto_trade_status", d_toggle)

        # 2. Insufficient wallet balance sets explicit INSUFFICIENT_WALLET_BALANCE reason in /api/status and /api/arbitrage
        empty_wb = {"is_connected": True, "wallet_address": "0x" + "1" * 40, "total_stable_usdt": 0.0, "eth": 0.05}
        with patch("app.get_auto_trade_enabled_users", return_value=[uid]), \
             patch("app.get_wallet_balances", return_value=empty_wb), \
             patch("app.config.EMERGENCY_STOP", False):
            c_empty = app_mod.run_auto_trader_cycle()
            self.assertEqual(c_empty["executed"], [])
            self.assertEqual(c_empty["skipped"], [(uid, "INSUFFICIENT_WALLET_BALANCE")])

        st_res = self.client.get("/api/status").get_json()
        arb_res = self.client.get("/api/arbitrage").get_json()
        self.assertEqual(st_res["status_code"], "INSUFFICIENT_WALLET_BALANCE")
        self.assertIn("0.0000", st_res["last_skip_reason"])
        self.assertEqual(arb_res["status_code"], "INSUFFICIENT_WALLET_BALANCE")

        # 3. Funded wallet ($10.00 USDC -> clamped $9.50 from $50.00 setting) with +$0.0061 net profit executes in LIVE mode (>= 0.005)
        import arbitrage as arb_mod
        arb_mod._user_last_trade.pop(uid, None)
        funded_wb = {"is_connected": True, "wallet_address": "0x" + "1" * 40, "total_stable_usdt": 10.0, "eth": 0.05}
        fake_market = {
            "chain_id": 42161,
            "arbitrage_available": True,
            "is_profitable": True,
            "token_pair": "ARB/USDC",
            "best_route": {
                "chain_id": 42161,
                "token_pair": "ARB/USDC",
                "buy_dex": "Uniswap_V3",
                "sell_dex": "PancakeSwap_V3",
                "amount_in": 9.5,
                "net_profit_usdt": 0.0061,
                "is_profitable": True,
                "execution_status": "EXECUTABLE",
                "max_price_impact_pct": 0.02,
            },
            "opportunities": [],
        }
        mock_quotes = {
            "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 1.000, "base_reserve": 50000.0, "quote_reserve": 50000.0, "fee_pct": 0.01},
            "PancakeSwap_V3": {"dex": "PancakeSwap_V3", "spot_price": 1.002, "base_reserve": 50000.0, "quote_reserve": 50100.0, "fee_pct": 0.01},
        }
        gas_ok = {"gas_units": 250000, "gas_price_wei": 20000000, "gas_price_gwei": 0.02, "gas_cost_usd": 0.0074, "l2_gas_cost_usd": 0.0074, "l1_fee_usd": 0.001, "total_gas_cost_usd": 0.0084, "is_gas_acceptable": True}
        exec_ok = {"success": True, "tx_hash": "0x" + "7" * 64, "trade": {"tx_hash": "0x" + "7" * 64, "net_profit": 0.0061}}

        with patch("app.get_auto_trade_enabled_users", return_value=[uid]), \
             patch("app.get_wallet_balances", return_value=funded_wb), \
             patch("app.analyze_market", return_value=fake_market) as mock_am, \
             patch("arbitrage.get_all_dex_quotes", return_value=mock_quotes), \
             patch("dex_engine.estimate_arbitrage_gas_cost_usd", return_value=gas_ok), \
             patch("arbitrage.resolve_user_contract_address", return_value="0x" + "2" * 40), \
             patch("arbitrage.execute_atomic_trade", return_value=exec_ok), \
             patch("arbitrage.save_trade"), \
             patch("arbitrage.send_trade_email_async"), \
             patch("wallet_manager.get_wallet_balances", return_value=funded_wb), \
             patch("app.config.PRIVATE_KEY", "0x" + "9" * 64), \
             patch("app.config.LIVE_MIN_NET_PROFIT_USDT", 0.005), \
             patch("app.config.EMERGENCY_STOP", False):
            c_ok = app_mod.run_auto_trader_cycle()
            self.assertEqual(c_ok["executed"], [uid], c_ok)
            self.assertAlmostEqual(float(mock_am.call_args[1]["custom_amount"]), 9.5, places=2)

        st_after = self.client.get("/api/status").get_json()
        self.assertEqual(st_after["status_code"], "FILLED")
        self.assertAlmostEqual(float(st_after["effective_trade_amount"]), 9.5, places=2)

        # Verify top-bar reason element in HTML & JS
        html_body = self.client.get("/").get_data(as_text=True)
        js_body = self.client.get("/static/app.js").get_data(as_text=True)
        self.assertIn('id="headerAutoTradeReason"', html_body)
        self.assertIn("updateAutoTradeHeaderReason", js_body)
        self.assertIn("fetchAutoTradeStatus", js_body)

    def test_dynamic_trade_size_profit_threshold_scaling(self):
        """Dynamic minimum profit scales with trade size via MIN_NET_PROFIT_PCT and persists across settings, APIs, auto-trader, and UI."""
        import app as app_mod

        uid = 2
        self.assertAlmostEqual(float(config.MIN_PROFIT_USDT), 0.0003, places=6)
        self.assertAlmostEqual(float(config.LIVE_MIN_NET_PROFIT_USDT), 0.0003, places=6)
        self.assertAlmostEqual(float(config.MIN_NET_PROFIT_PCT), 0.003, places=4)
        self.assertAlmostEqual(config.compute_required_net_profit_usdt(5.0, trading_mode="LIVE"), 0.0003, places=6)
        self.assertAlmostEqual(config.compute_required_net_profit_usdt(50.0, trading_mode="LIVE"), 0.0015, places=6)
        self.assertAlmostEqual(config.compute_required_net_profit_usdt(100.0, trading_mode="LIVE"), 0.0030, places=6)

        # Save min_net_profit_pct via POST /api/settings and confirm GET persistence
        res_post = self.client.post("/api/settings", json={"trade_amount": 50.0, "min_profit": 0.005, "min_net_profit_pct": 0.05})
        self.assertEqual(res_post.status_code, 200)
        res_get = self.client.get("/api/settings")
        self.assertEqual(res_get.status_code, 200)
        self.assertAlmostEqual(float(res_get.get_json()["settings"]["min_net_profit_pct"]), 0.05, places=4)

        # /api/status reports scaled threshold ($0.025 for $50 trade)
        st_50 = self.client.get("/api/status").get_json()
        self.assertAlmostEqual(float(st_50["min_profit_threshold"]), 0.025, places=6)
        self.assertAlmostEqual(float(st_50["min_net_profit_pct"]), 0.05, places=4)

        # /api/arbitrage/quote scales required_net_profit_usdt dynamically with requested amount
        mock_mkt = {
            "chain_id": 42161,
            "arbitrage_available": True,
            "is_profitable": False,
            "token_pair": "WETH/USDC",
            "gas_cost_usdt": 0.01,
            "best_route": {
                "chain_id": 42161,
                "token_pair": "WETH/USDC",
                "buy_dex": "Uniswap_V3",
                "sell_dex": "PancakeSwap_V3",
                "amount_in": 50.0,
                "buy_fee_pct": 0.01,
                "sell_fee_pct": 0.01,
                "dex_fees_usdt": 0.01,
                "gas_cost_usdt": 0.01,
                "net_profit_usdt": 0.012,
                "execution_status": "EXECUTABLE",
            },
        }
        with patch("app.analyze_market", return_value=mock_mkt):
            q_50 = self.client.get("/api/arbitrage/quote?chain_id=42161&amount=50&symbol=WETH/USDC").get_json()
            self.assertAlmostEqual(float(q_50["required_net_profit_usdt"]), 0.025, places=6)
            self.assertAlmostEqual(float(q_50["min_net_profit_pct"]), 0.05, places=4)
            # break_even_pct = (0.01 + 0.01 + 0.025) / 50 * 100 = 0.09%
            self.assertAlmostEqual(float(q_50["break_even_pct"]), 0.09, places=4)

        # Auto-trader skips $50 trade if net_profit=$0.012 (< $0.025 required), even though $0.012 >= $0.005 flat floor
        import arbitrage as arb_mod
        arb_mod._user_last_trade.pop(uid, None)
        database.save_bot_setting("chain_id", 42161, user_id=uid)
        database.save_bot_setting("auto_trade", True, user_id=uid)
        database.save_bot_setting("trading_mode", "LIVE", user_id=uid)
        database.save_bot_setting("live_trading_armed", True, user_id=uid)
        database.save_bot_setting("emergency_stop", False, user_id=uid)
        database.save_bot_setting("trade_amount", 50.0, user_id=uid)
        database.save_bot_setting("max_trade_amount", 100.0, user_id=uid)
        database.save_bot_setting("min_profit", 0.005, user_id=uid)
        database.save_bot_setting("min_net_profit_pct", 0.05, user_id=uid)
        database.save_bot_setting("wallet_address", "0x" + "1" * 40, user_id=uid)
        mock_mkt_edge = {**mock_mkt, "is_profitable": True}
        funded_100 = {"is_connected": True, "wallet_address": "0x" + "1" * 40, "total_stable_usdt": 100.0, "eth": 0.05}
        with patch("app.get_auto_trade_enabled_users", return_value=[uid]), \
             patch("app.get_wallet_balances", return_value=funded_100), \
             patch("app.analyze_market", return_value=mock_mkt_edge), \
             patch("app.config.MAX_TRADE_AMOUNT", 100.0), \
             patch("app.config.LIVE_MIN_NET_PROFIT_USDT", 0.005), \
             patch("app.config.EMERGENCY_STOP", False):
            cyc = app_mod.run_auto_trader_cycle()
            self.assertEqual(cyc["executed"], [])
            self.assertEqual(cyc["skipped"], [(uid, "BELOW_MIN_PROFIT")])
        st_skip = self.client.get("/api/status").get_json()
        self.assertEqual(st_skip["status_code"], "BELOW_MIN_PROFIT_THRESHOLD")
        self.assertAlmostEqual(float(st_skip["min_profit_threshold"]), 0.025, places=6)

        # Verify UI controls and dynamic helper exist in HTML/JS
        html_body = self.client.get("/").get_data(as_text=True)
        js_body = self.client.get("/static/app.js").get_data(as_text=True)
        self.assertIn('id="cfgMinNetProfitPct"', html_body)
        self.assertIn('id="arbMinNetLabel"', html_body)
        self.assertIn("computeRequiredNetProfitUsdt", js_body)
        self.assertIn("Math.max(0.0003", js_body)

    def test_min_pool_liquidity_guard_filters_dashboard_and_auto_trader(self):
        """MIN_POOL_LIQUIDITY_USD (default 5000) flags illiquid pools, excludes from auto-trader, exposes fields on /api/live-spreads, and wires UI toggle."""
        import app as app_mod
        import arbitrage as arb_mod

        uid = 2
        self.assertAlmostEqual(float(config.MIN_POOL_LIQUIDITY_USD), 5000.0, places=2)
        self.assertAlmostEqual(config.get_min_pool_liquidity_usd(), 5000.0, places=2)

        # 1. Settings GET/POST persistence for min_pool_liquidity_usd
        res_post = self.client.post("/api/settings", json={"min_pool_liquidity_usd": 5000.0})
        self.assertEqual(res_post.status_code, 200)
        res_get = self.client.get("/api/settings")
        self.assertEqual(res_get.status_code, 200)
        self.assertAlmostEqual(float(res_get.get_json()["settings"]["min_pool_liquidity_usd"]), 5000.0, places=2)

        # 2. Arbitrage pair scanner marks low-TVL pools (< $5000) as is_illiquid=True and is_profitable=False
        low_liq_quotes = {
            "DeltaSwap_V2": {
                "dex": "DeltaSwap_V2",
                "spot_price": 1.00,
                "base_reserve": 1000.0,
                "quote_reserve": 1000.0,  # $2,000 TVL < $5,000 min (~0.5% price impact <= 1% cap)
                "pool_tvl_usd": 2000.0,
                "fee_pct": 0.01,
                "fee_tier_bps": 100,
                "is_v3": False,
                "execution_status": "EXECUTABLE",
                "source": "on-chain-rpc",
            },
            "Uniswap_V3": {
                "dex": "Uniswap_V3",
                "spot_price": 1.02,
                "base_reserve": 100_000.0,
                "quote_reserve": 102_000.0,  # $204,000 TVL >= $5,000 min (+2.0% > 1.2% high-fee gate)
                "pool_tvl_usd": 204_000.0,
                "fee_pct": 0.01,
                "fee_tier_bps": 100,
                "is_v3": True,
                "execution_status": "EXECUTABLE",
                "source": "on-chain-rpc",
            },
        }
        gas_ok = {"gas_price_gwei": 0.02, "gas_cost_usd": 0.008, "l2_gas_cost_usd": 0.008, "is_gas_acceptable": True}
        prev_v3_only = database.load_all_bot_settings(user_id=uid).get("low_fee_v3_only")
        database.save_bot_setting("low_fee_v3_only", False, user_id=uid)
        try:
            with patch("arbitrage.get_all_dex_quotes", return_value=low_liq_quotes), \
                 patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value=gas_ok), \
                 patch("arbitrage.is_v3_execution_ready", return_value=True):
                mkt_ill = arb_mod.analyze_market(custom_amount=5.0, chain_id=42161, user_id=uid, symbol="ARB/USDC", trading_mode="LIVE", scan_all_pairs=False)
        finally:
            if prev_v3_only is not None:
                database.save_bot_setting("low_fee_v3_only", prev_v3_only, user_id=uid)
        br_ill = mkt_ill["best_route"]
        self.assertTrue(br_ill["is_illiquid"])
        self.assertFalse(br_ill["is_profitable"])
        self.assertEqual(br_ill["profitability_status"], "ILLIQUID")
        self.assertAlmostEqual(float(br_ill["buy_pool_liquidity_usd"]), 2000.0, places=2)
        self.assertAlmostEqual(float(br_ill["sell_pool_liquidity_usd"]), 204000.0, places=2)

        # 3. /api/live-spreads exposes buy_pool_liquidity_usd, sell_pool_liquidity_usd, is_illiquid, and ranks liquid above illiquid
        app_mod._LIVE_SPREADS_CACHE.clear()
        mock_rows_by_pair = {
            "ARB/USDC": {"buy_dex": "DeltaSwap_V2", "sell_dex": "Uniswap_V3", "buy_price": 0.25, "sell_price": 0.255, "spread_pct": 2.00, "net_profit_usdt": 0.08, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.009, "buy_pool_liquidity_usd": 1200.0, "sell_pool_liquidity_usd": 150000.0, "is_illiquid": True, "execution_status": "EXECUTABLE"},
            "WETH/USDC": {"buy_dex": "Uniswap_V3", "sell_dex": "PancakeSwap_V3", "buy_price": 3000.0, "sell_price": 3015.0, "spread_pct": 0.50, "net_profit_usdt": 0.015, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.009, "buy_pool_liquidity_usd": 2500000.0, "sell_pool_liquidity_usd": 1800000.0, "is_illiquid": False, "execution_status": "EXECUTABLE"},
            "WETH/USDT": {"buy_dex": "Uniswap_V3", "sell_dex": "Camelot_V3", "buy_price": 3000.0, "sell_price": 3000.6, "spread_pct": 0.02, "net_profit_usdt": -0.009, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.009, "buy_pool_liquidity_usd": 800000.0, "sell_pool_liquidity_usd": 600000.0, "is_illiquid": False, "execution_status": "EXECUTABLE"},
            "USDC/USDT": {"buy_dex": "Uniswap_V3", "sell_dex": "PancakeSwap_V3", "buy_price": 1.0000, "sell_price": 1.0001, "spread_pct": 0.01, "net_profit_usdt": -0.009, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.009, "buy_pool_liquidity_usd": 5000000.0, "sell_pool_liquidity_usd": 4000000.0, "is_illiquid": False, "execution_status": "EXECUTABLE"},
            "GMX/USDC": {"buy_dex": "Camelot_V3", "sell_dex": "Uniswap_V3", "buy_price": 7.00, "sell_price": 7.001, "spread_pct": 0.014, "net_profit_usdt": -0.009, "dex_fees_usdt": 0.002, "gas_cost_usdt": 0.009, "buy_pool_liquidity_usd": 120000.0, "sell_pool_liquidity_usd": 350000.0, "is_illiquid": False, "execution_status": "EXECUTABLE"},
            "PENDLE/USDC": {"buy_dex": "Camelot_V3", "sell_dex": "Uniswap_V3", "buy_price": 3.50, "sell_price": 3.501, "spread_pct": 0.028, "net_profit_usdt": -0.008, "dex_fees_usdt": 0.002, "gas_cost_usdt": 0.009, "buy_pool_liquidity_usd": 90000.0, "sell_pool_liquidity_usd": 220000.0, "is_illiquid": False, "execution_status": "EXECUTABLE"},
        }
        try:
            with patch("arbitrage.analyze_market", side_effect=lambda **kw: {"token_pair": kw["symbol"], "best_route": dict(mock_rows_by_pair[kw["symbol"]], token_pair=kw["symbol"])}):
                res_ls = self.client.get("/api/live-spreads")
            self.assertEqual(res_ls.status_code, 200)
            ls_data = res_ls.get_json()
            self.assertAlmostEqual(float(ls_data["min_pool_liquidity_usd"]), 5000.0, places=2)
            rows_map = {r["pair"]: r for r in ls_data["rows"]}
            self.assertTrue(rows_map["ARB/USDC"]["is_illiquid"])
            self.assertEqual(rows_map["ARB/USDC"]["status"], "ILLIQUID")
            self.assertAlmostEqual(float(rows_map["ARB/USDC"]["buy_pool_liquidity_usd"]), 1200.0, places=2)
            self.assertAlmostEqual(float(rows_map["ARB/USDC"]["sell_pool_liquidity_usd"]), 150000.0, places=2)
            self.assertFalse(rows_map["WETH/USDC"]["is_illiquid"])
            self.assertEqual(ls_data["best_pair"], "WETH/USDC")
        finally:
            app_mod._LIVE_SPREADS_CACHE.clear()

        # 4. Auto-Trader blocks ILLIQUID routes cleanly
        database.save_bot_setting("chain_id", 42161, user_id=uid)
        database.save_bot_setting("auto_trade", True, user_id=uid)
        database.save_bot_setting("trading_mode", "LIVE", user_id=uid)
        database.save_bot_setting("live_trading_armed", True, user_id=uid)
        database.save_bot_setting("emergency_stop", False, user_id=uid)
        database.save_bot_setting("trade_amount", 5.0, user_id=uid)
        database.save_bot_setting("min_pool_liquidity_usd", 5000.0, user_id=uid)
        database.save_bot_setting("wallet_address", "0x" + "1" * 40, user_id=uid)
        funded_wb = {"is_connected": True, "wallet_address": "0x" + "1" * 40, "total_stable_usdt": 100.0, "eth": 0.05}
        with patch("app.get_auto_trade_enabled_users", return_value=[uid]), \
             patch("app.get_wallet_balances", return_value=funded_wb), \
             patch("app.analyze_market", return_value=mkt_ill), \
             patch("app.config.EMERGENCY_STOP", False):
            cyc = app_mod.run_auto_trader_cycle()
            self.assertEqual(cyc["executed"], [])
            self.assertEqual(cyc["skipped"], [(uid, "ILLIQUID_POOL")])
        st_ill = self.client.get("/api/status").get_json()
        self.assertEqual(st_ill["status_code"], "ILLIQUID_POOL")

        # 5. HTML & JS UI verification
        html_body = self.client.get("/").get_data(as_text=True)
        js_body = self.client.get("/static/app.js").get_data(as_text=True)
        self.assertIn('id="chkHideIlliquidPools"', html_body)
        self.assertIn("checked", html_body[html_body.index('id="chkHideIlliquidPools"'):html_body.index('id="chkHideIlliquidPools"') + 120])
        self.assertIn('id="cfgMinPoolLiquidity"', html_body)
        self.assertIn("toggleHideIlliquidPools", js_body)

    def test_low_fee_v3_only_scanner_and_auto_trader_filter(self):
        """LOW_FEE_V3_ONLY excludes *_V2 DEXes from candidate routes, keeps V3 low-fee spreads (~0.10%-0.15%), and persists toggle in settings/UI."""
        import app as app_mod
        import arbitrage as arb_mod

        uid = 2
        self.assertTrue(config.LOW_FEE_V3_ONLY)
        self.assertTrue(config.get_low_fee_v3_only())
        self.assertAlmostEqual(float(config.MIN_NET_PROFIT_PCT), 0.003, places=4)

        # 1. Settings persistence for low_fee_v3_only
        res_off = self.client.post("/api/settings", json={"low_fee_v3_only": False})
        self.assertEqual(res_off.status_code, 200)
        self.assertFalse(self.client.get("/api/settings").get_json()["settings"]["low_fee_v3_only"])
        res_on = self.client.post("/api/settings", json={"low_fee_v3_only": True})
        self.assertEqual(res_on.status_code, 200)
        self.assertTrue(self.client.get("/api/settings").get_json()["settings"]["low_fee_v3_only"])

        # 2. Candidate route scanner excludes *_V2 pools when low_fee_v3_only=True and allows them when False
        mixed_quotes = {
            "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 3000.0, "base_reserve": 500.0, "quote_reserve": 1_500_000.0, "pool_tvl_usd": 3_000_000.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            "PancakeSwap_V3": {"dex": "PancakeSwap_V3", "spot_price": 3004.5, "base_reserve": 500.0, "quote_reserve": 1_502_250.0, "pool_tvl_usd": 3_004_500.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            "Camelot_V3": {"dex": "Camelot_V3", "spot_price": 3002.0, "base_reserve": 500.0, "quote_reserve": 1_501_000.0, "pool_tvl_usd": 3_002_000.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 3045.0, "base_reserve": 500.0, "quote_reserve": 1_522_500.0, "pool_tvl_usd": 3_045_000.0, "fee_pct": 0.30, "fee_tier_bps": 3000, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            "PancakeSwap_V2": {"dex": "PancakeSwap_V2", "spot_price": 3050.0, "base_reserve": 500.0, "quote_reserve": 1_525_000.0, "pool_tvl_usd": 3_050_000.0, "fee_pct": 0.25, "fee_tier_bps": 2500, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            "DeltaSwap_V2": {"dex": "DeltaSwap_V2", "spot_price": 3060.0, "base_reserve": 500.0, "quote_reserve": 1_530_000.0, "pool_tvl_usd": 3_060_000.0, "fee_pct": 0.30, "fee_tier_bps": 3000, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
        }
        gas_ok = {"gas_price_gwei": 0.02, "gas_cost_usd": 0.008, "l2_gas_cost_usd": 0.008, "is_gas_acceptable": True}
        database.save_bot_setting("low_fee_v3_only", True, user_id=uid)
        with patch("arbitrage.get_all_dex_quotes", return_value=mixed_quotes), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value=gas_ok), \
             patch("arbitrage.is_v3_execution_ready", return_value=True):
            mkt_v3 = arb_mod.analyze_market(custom_amount=15.0, chain_id=42161, user_id=uid, symbol="WETH/USDC", trading_mode="LIVE", scan_all_pairs=False)
            self.assertTrue(all(
                (not o["buy_dex"].endswith("_V2")) and (not o["sell_dex"].endswith("_V2"))
                for o in mkt_v3["opportunities"]
            ))
            self.assertEqual(mkt_v3["best_route"]["buy_dex"], "Uniswap_V3")
            self.assertEqual(mkt_v3["best_route"]["sell_dex"], "PancakeSwap_V3")

            database.save_bot_setting("low_fee_v3_only", False, user_id=uid)
            mkt_all = arb_mod.analyze_market(custom_amount=15.0, chain_id=42161, user_id=uid, symbol="WETH/USDC", trading_mode="LIVE", scan_all_pairs=False)
            self.assertTrue(any(
                o["buy_dex"].endswith("_V2") or o["sell_dex"].endswith("_V2")
                for o in mkt_all["opportunities"]
            ))

        # 3. Auto-Trader blocks leftover *_V2 route when low_fee_v3_only=True
        database.save_bot_setting("low_fee_v3_only", True, user_id=uid)
        database.save_bot_setting("chain_id", 42161, user_id=uid)
        database.save_bot_setting("auto_trade", True, user_id=uid)
        database.save_bot_setting("trading_mode", "LIVE", user_id=uid)
        database.save_bot_setting("live_trading_armed", True, user_id=uid)
        database.save_bot_setting("emergency_stop", False, user_id=uid)
        database.save_bot_setting("trade_amount", 15.0, user_id=uid)
        database.save_bot_setting("wallet_address", "0x" + "1" * 40, user_id=uid)
        v2_only_mkt = {
            "chain_id": 42161,
            "arbitrage_available": True,
            "is_profitable": True,
            "token_pair": "WETH/USDC",
            "best_route": {
                "chain_id": 42161,
                "token_pair": "WETH/USDC",
                "buy_dex": "SushiSwap_V2",
                "sell_dex": "PancakeSwap_V2",
                "amount_in": 15.0,
                "net_profit_usdt": 0.05,
                "is_profitable": True,
                "is_illiquid": False,
                "execution_status": "EXECUTABLE",
            },
            "opportunities": [],
        }
        funded_wb = {"is_connected": True, "wallet_address": "0x" + "1" * 40, "total_stable_usdt": 100.0, "eth": 0.05}
        with patch("app.get_auto_trade_enabled_users", return_value=[uid]), \
             patch("app.get_wallet_balances", return_value=funded_wb), \
             patch("app.analyze_market", return_value=v2_only_mkt), \
             patch("app.config.EMERGENCY_STOP", False):
            cyc = app_mod.run_auto_trader_cycle()
            self.assertEqual(cyc["executed"], [])
            self.assertEqual(cyc["skipped"], [(uid, "LOW_FEE_V3_ONLY")])
        st_v3 = self.client.get("/api/status").get_json()
        self.assertEqual(st_v3["status_code"], "LOW_FEE_V3_ONLY_FILTER")

        # 4. /api/live-spreads reflects V3-only required spread (~0.11%) and HTML/JS toggle presence
        app_mod._LIVE_SPREADS_CACHE.clear()
        with patch("arbitrage.analyze_market", return_value=mkt_v3):
            ls = self.client.get("/api/live-spreads?amount=15").get_json()
        self.assertTrue(ls["low_fee_v3_only"])
        weth_row = next(r for r in ls["rows"] if r["pair"] == "WETH/USDC")
        self.assertLess(float(weth_row["break_even_pct"]), 0.20)
        self.assertEqual(weth_row["route"], "Uniswap_V3 -> PancakeSwap_V3")

        html_body = self.client.get("/").get_data(as_text=True)
        js_body = self.client.get("/static/app.js").get_data(as_text=True)
        self.assertIn('id="cfgLowFeeV3Only"', html_body)
        self.assertIn("Low-Fee V3 Pools Only (Lower Required Spread)", html_body)
        self.assertIn("checked", html_body[html_body.index('id="cfgLowFeeV3Only"'):html_body.index('id="cfgLowFeeV3Only"') + 120])
        self.assertIn("cfgLowFeeV3Only", js_body)

        # 5. Background 24/7 spread logger strictly excludes *_V2 (e.g. DeltaSwap_V2 -> Uniswap_V3) and illiquid rows when LOW_FEE_V3_ONLY=True
        import database as _db_mod
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(config, "DATABASE_NAME", os.path.join(tmpdir, "v3_logger_guard.db")), \
             patch.object(config, "SPREAD_LOGS_DIR", os.path.join(tmpdir, "logs"), create=True):
            _db_mod.create_database()
            _db_mod.ensure_spread_logs_table()
            app_mod.clear_latest_live_quotes()
            mixed_rows = {
                "GMX/USDC": {"buy_dex": "DeltaSwap_V2", "sell_dex": "Uniswap_V3", "buy_price": 7.00, "sell_price": 7.154, "spread_pct": 2.20, "net_profit_usdt": -0.7076, "dex_fees_usdt": 0.025, "gas_cost_usdt": 0.0095, "is_illiquid": True, "execution_status": "EXECUTABLE"},
                "WETH/USDC": {"buy_dex": "Uniswap_V3", "sell_dex": "PancakeSwap_V3", "buy_price": 3000.0, "sell_price": 3004.5, "spread_pct": 0.15, "net_profit_usdt": -0.002, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.0095, "buy_pool_liquidity_usd": 2_000_000.0, "sell_pool_liquidity_usd": 1_500_000.0, "is_illiquid": False, "execution_status": "EXECUTABLE"},
                "ARB/USDC": {"buy_dex": "SushiSwap_V2", "sell_dex": "PancakeSwap_V2", "buy_price": 0.25, "sell_price": 0.254, "spread_pct": 1.60, "net_profit_usdt": 0.04, "dex_fees_usdt": 0.015, "gas_cost_usdt": 0.0095, "buy_pool_liquidity_usd": 100_000.0, "sell_pool_liquidity_usd": 100_000.0, "is_illiquid": False, "execution_status": "EXECUTABLE"},
                "WETH/USDT": {"buy_dex": "Uniswap_V3", "sell_dex": "Camelot_V3", "buy_price": 3000.0, "sell_price": 3001.5, "spread_pct": 0.05, "net_profit_usdt": -0.007, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.0095, "buy_pool_liquidity_usd": 1_000_000.0, "sell_pool_liquidity_usd": 900_000.0, "is_illiquid": False, "execution_status": "EXECUTABLE"},
                "USDC/USDT": {"buy_dex": "Uniswap_V3", "sell_dex": "PancakeSwap_V3", "buy_price": 1.0000, "sell_price": 1.0003, "spread_pct": 0.03, "net_profit_usdt": -0.008, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.0095, "buy_pool_liquidity_usd": 5_000_000.0, "sell_pool_liquidity_usd": 4_000_000.0, "is_illiquid": False, "execution_status": "EXECUTABLE"},
                "PENDLE/USDC": {"buy_dex": "Camelot_V3", "sell_dex": "Uniswap_V3", "buy_price": 3.50, "sell_price": 3.502, "spread_pct": 0.057, "net_profit_usdt": -0.006, "dex_fees_usdt": 0.001, "gas_cost_usdt": 0.0095, "buy_pool_liquidity_usd": 500_000.0, "sell_pool_liquidity_usd": 800_000.0, "is_illiquid": False, "execution_status": "EXECUTABLE"},
            }
            with patch("arbitrage.analyze_market", side_effect=lambda **kw: {"token_pair": kw["symbol"], "best_route": dict(mixed_rows[kw["symbol"]], token_pair=kw["symbol"])}):
                tick_v3 = app_mod.collect_max_spread_log_tick(chain_id=42161, trade_amount=5.0)
            self.assertIsNotNone(tick_v3)
            self.assertEqual(tick_v3["pair"], "WETH/USDC")
            self.assertEqual(tick_v3["buy_dex"], "Uniswap_V3")
            self.assertEqual(tick_v3["sell_dex"], "PancakeSwap_V3")
            self.assertFalse(tick_v3["buy_dex"].endswith("_V2"))
            self.assertFalse(tick_v3["sell_dex"].endswith("_V2"))
            app_mod.clear_latest_live_quotes()

    def test_quote_token_status_messages_and_cache_invalidation_and_polling_guards(self):
        """Verify dynamic USDC/USDT quote tokens in status strings, immediate cache clear on settings/pair update, and JS version/abort guards."""
        import app as app_mod
        import arbitrage as arb_mod

        prev_settings = database.load_all_bot_settings(user_id=2)
        try:
            self.client.post("/api/auto-trade", json={"enabled": True})
            self.client.post("/api/settings", json={"chain_id": 42161, "symbol": "WETH/USDC", "pair_mode": "manual", "trade_amount": 5.0})

            usdc_mkt = {
                "chain_id": 42161,
                "symbol": "WETH/USDC",
                "token_pair": "WETH/USDC",
                "arbitrage_available": True,
                "is_profitable": False,
                "scan_ms": 12.0,
                "best_route": {
                    "chain_id": 42161,
                    "token_pair": "WETH/USDC",
                    "buy_dex": "Uniswap_V3",
                    "sell_dex": "PancakeSwap_V3",
                    "amount_in": 5.0,
                    "net_profit_usdt": -0.0085,
                    "dex_fees_usdt": 0.001,
                    "gas_cost_usdt": 0.0095,
                    "spread_pct": 0.02,
                    "is_profitable": False,
                    "execution_status": "EXECUTABLE",
                },
                "opportunities": [],
                "prices": {"Uniswap_V3": 3000.0, "PancakeSwap_V3": 3000.6},
                "dex_prices": {},
                "reserves": {},
            }
            with patch("app.analyze_market", return_value=usdc_mkt), \
                 patch("app.config.EMERGENCY_STOP", False):
                res_usdc = self.client.get("/api/market?chain_id=42161&symbol=WETH/USDC&amount=5")
                self.assertEqual(res_usdc.status_code, 200)
                body_usdc = res_usdc.get_json()
                self.assertEqual(body_usdc["execution_status"], "STANDBY: Unprofitable spread (Net: -$0.0085 USDC)")
                self.assertNotIn("USDT)", body_usdc["execution_status"])
                self.assertIn("USDC", body_usdc["auto_trade_status"]["reason"])

            st_usdc = self.client.get("/api/status?chain_id=42161").get_json()
            self.assertEqual(st_usdc["quote_symbol"], "USDC")

            # Verify WETH/USDT still uses USDT dynamically
            usdt_mkt = {
                **usdc_mkt,
                "symbol": "WETH/USDT",
                "token_pair": "WETH/USDT",
                "best_route": {**usdc_mkt["best_route"], "token_pair": "WETH/USDT"},
            }
            with patch("app.analyze_market", return_value=usdt_mkt), \
                 patch("app.config.EMERGENCY_STOP", False):
                res_usdt = self.client.get("/api/market?chain_id=42161&symbol=WETH/USDT&amount=5")
                self.assertEqual(res_usdt.status_code, 200)
                self.assertEqual(res_usdt.get_json()["execution_status"], "STANDBY: Unprofitable spread (Net: -$0.0085 USDT)")

            # Verify POST /api/settings invalidates BOTH _MARKET_CACHE and _LIVE_SPREADS_CACHE immediately
            arb_mod._MARKET_CACHE["stale_test_key"] = {"ts": time.time(), "val": 123}
            with app_mod._LIVE_SPREADS_CACHE_LOCK:
                app_mod._LIVE_SPREADS_CACHE[(42161, 5.0, 1)] = {"stored_at": time.monotonic(), "payload": {"rows": []}}

            res_set = self.client.post("/api/settings", json={"trade_amount": 25.0})
            self.assertEqual(res_set.status_code, 200)
            self.assertEqual(float(res_set.get_json()["settings"]["trade_amount"]), 25.0)
            self.assertNotIn("stale_test_key", arb_mod._MARKET_CACHE)
            with app_mod._LIVE_SPREADS_CACHE_LOCK:
                self.assertEqual(len(app_mod._LIVE_SPREADS_CACHE), 0)

            # Verify /api/pair/switch invalidates both caches too
            arb_mod._MARKET_CACHE["stale_pair_key"] = {"ts": time.time(), "val": 456}
            with app_mod._LIVE_SPREADS_CACHE_LOCK:
                app_mod._LIVE_SPREADS_CACHE[(42161, 25.0, 1)] = {"stored_at": time.monotonic(), "payload": {"rows": []}}
            res_sw = self.client.post("/api/pair/switch", json={"chain_id": 42161, "symbol": "ARB/USDC", "pair_mode": "manual"})
            self.assertEqual(res_sw.status_code, 200)
            self.assertNotIn("stale_pair_key", arb_mod._MARKET_CACHE)
            with app_mod._LIVE_SPREADS_CACHE_LOCK:
                self.assertEqual(len(app_mod._LIVE_SPREADS_CACHE), 0)

            js_body = self.client.get("/static/app.js").get_data(as_text=True)
            for token in (
                "currentSettingsVersion",
                "bumpSettingsVersion",
                "_pollAbortControllers",
                "AbortController",
                "AbortError",
                "formatStatusWithQuoteCurrency",
                "bestRoute?.slippage_pct",
                "json?.settings",
            ):
                self.assertIn(token, js_body)
        finally:
            self.client.post("/api/auto-trade", json={"enabled": bool(prev_settings.get("auto_trade", False))})
            for k in ("chain_id", "symbol", "pair_mode", "trade_amount", "low_fee_v3_only", "min_net_profit_pct"):
                if k in prev_settings and prev_settings[k] is not None:
                    database.save_bot_setting(k, prev_settings[k], user_id=2)

    def test_address_checksum_normalization_for_simulation_and_settings(self):
        """Verify all config, DB/UI settings, JS router/adapter addresses, and simulate_on_chain params normalize to EIP-55 checksum."""
        from web3 import Web3
        import live_executor

        # 1. All configured CHAIN_REGISTRY addresses across chains (esp. Arbitrum 42161 Camelot_V3 & Arbswap_V2) are EIP-55 checksummed
        for cid, cfg in config.CHAIN_REGISTRY.items():
            for sec in ("routers", "factories"):
                for name, addr in (cfg.get(sec) or {}).items():
                    if addr:
                        self.assertTrue(Web3.is_checksum_address(addr), f"Non-checksum address in cid={cid} {sec}.{name}: {addr}")
            for sym, tok in (cfg.get("tokens") or {}).items():
                addr = tok.get("address") if isinstance(tok, dict) else tok
                if addr:
                    self.assertTrue(Web3.is_checksum_address(addr), f"Non-checksum token in cid={cid} {sym}: {addr}")
            for proto, pcfg in (cfg.get("v3_protocols") or {}).items():
                for fk in ("quoter_v2", "swap_router", "factory", "adapter_address"):
                    addr = pcfg.get(fk)
                    if addr:
                        self.assertTrue(Web3.is_checksum_address(addr), f"Non-checksum v3 field in cid={cid} {proto}.{fk}: {addr}")

        # 2. Lowercase wallet_address & adapter_address sent via /api/settings normalize cleanly to EIP-55 checksum
        prev = database.load_all_bot_settings(user_id=2)
        try:
            raw_lower_wallet = "0x36df03caefd7ce6d48a01c76f95904281897195c"
            res = self.client.post("/api/settings", json={"wallet_address": f" {raw_lower_wallet} "})
            self.assertEqual(res.status_code, 200)
            saved_wallet = res.get_json()["settings"]["wallet_address"]
            self.assertEqual(saved_wallet, Web3.to_checksum_address(raw_lower_wallet))
            self.assertTrue(Web3.is_checksum_address(saved_wallet))

            # Empty wallet_address in /api/settings must NOT wipe an active connected wallet
            res_empty_w = self.client.post("/api/settings", json={"wallet_address": ""})
            self.assertEqual(res_empty_w.status_code, 200)
            self.assertEqual(res_empty_w.get_json()["settings"]["wallet_address"], saved_wallet)
            self.assertIn("https://testingcryptobot.duckdns.org", config.ALLOWED_ORIGINS)

            # 3. _build_arb_params_tuple produces strict EIP-55 checksum addresses for Camelot_V3 + Uniswap_V3
            plan = {
                "chain_id": 42161,
                "token_pair": "ARB/USDC",
                "buy_dex": "Uniswap_V3",
                "sell_dex": "Camelot_V3",
                "amount_in": 5.0,
                "buy_price": 0.25,
                "sell_price": 0.252,
                "gas_cost_usdt": 0.0095,
                "contract_address": "0x64575d8b02ae847a07ff477b3027b0a1faf0b563",
            }
            with patch("dex_engine.is_contract_v3_capable", return_value=True):
                params, meta = live_executor._build_arb_params_tuple(plan, 42161, user_settings=prev)
            for key in ("router_buy", "router_sell", "quoter_buy", "quoter_sell", "token_in", "token_out"):
                self.assertTrue(Web3.is_checksum_address(meta[key]), f"{key} not checksummed: {meta[key]}")

            # 4. static/app.js uses checksummed Camelot_V3 / Arbswap_V2 literals and toChecksumAddress()
            js_body = self.client.get("/static/app.js").get_data(as_text=True)
            self.assertIn("0x1F721E2E82F6676FCE4eA07A5958cF098D339e18", js_body)
            self.assertIn("0xD01319f4b65b79124549dE409D36F25e04B3e551", js_body)
            self.assertIn("function toChecksumAddress(", js_body)
            self.assertIn("toChecksumAddress(routers[buyDexName]", js_body)
        finally:
            for k in ("wallet_address", "contract_address", "chain_id"):
                if k in prev and prev[k] is not None:
                    database.save_bot_setting(k, prev[k], user_id=2)

    def test_live_trading_armed_persists_across_restart_and_chain_switch(self):
        """Verify live_trading_armed persists across restarts, chain switches, and mode changes until Disarm or Emergency Stop."""
        import app as app_mod

        prev = database.load_all_bot_settings(user_id=2)
        orig_armed_global = config.LIVE_TRADING_ARMED
        try:
            self.client.post("/api/emergency-stop", json={"active": False})
            res_arm = self.client.post("/api/trade/arm", json={"arm": True, "confirm_live": True})
            self.assertEqual(res_arm.status_code, 200)
            self.assertTrue(res_arm.get_json()["live_trading_armed"])

            # Chain switch and trading_mode toggle must NOT disarm live_trading_armed
            res_sw = self.client.post("/api/chain/switch", json={"chain_id": 42161})
            self.assertEqual(res_sw.status_code, 200)
            self.assertTrue(bool(database.load_all_bot_settings(user_id=2).get("live_trading_armed")))

            res_mode = self.client.post("/api/settings", json={"trading_mode": "MOCK"})
            self.assertEqual(res_mode.status_code, 200)
            self.assertTrue(res_mode.get_json()["settings"]["live_trading_armed"])

            res_live_mode = self.client.post("/api/settings", json={"trading_mode": "LIVE"})
            self.assertEqual(res_live_mode.status_code, 200)
            self.assertTrue(res_live_mode.get_json()["settings"]["live_trading_armed"])

            # Simulated server restart check: DB armed state survives and /api/health reports armed
            self.assertTrue(app_mod._has_persisted_armed_live_user())
            config.LIVE_TRADING_ARMED = bool(app_mod._has_persisted_armed_live_user())
            self.assertTrue(config.LIVE_TRADING_ARMED)
            self.assertTrue(self.client.get("/api/health").get_json()["live_trading_armed"])

            # Armed user proceeds past arming gate on /api/trade (never NOT_ARMED)
            res_trade = self.client.post("/api/trade", json={"trade_amount": 5.0})
            self.assertNotEqual((res_trade.get_json() or {}).get("status"), "NOT_ARMED")

            # Explicitly clicking Disarm disarms live_trading_armed
            res_disarm = self.client.post("/api/trade/arm", json={"arm": False})
            self.assertEqual(res_disarm.status_code, 200)
            self.assertFalse(res_disarm.get_json()["live_trading_armed"])
            self.assertFalse(bool(database.load_all_bot_settings(user_id=2).get("live_trading_armed")))

            # Unarmed user is still blocked with NOT_ARMED even if global LIVE_TRADING_ARMED is True
            config.LIVE_TRADING_ARMED = True
            res_blocked = self.client.post("/api/trade", json={"trade_amount": 5.0})
            self.assertEqual(res_blocked.status_code, 400)
            self.assertEqual(res_blocked.get_json()["status"], "NOT_ARMED")

            # Re-arm then trigger Emergency Stop -> disarms live_trading_armed
            self.client.post("/api/trade/arm", json={"arm": True, "confirm_live": True})
            self.assertTrue(bool(database.load_all_bot_settings(user_id=2).get("live_trading_armed")))
            res_kill = self.client.post("/api/emergency-stop", json={"active": True})
            self.assertEqual(res_kill.status_code, 200)
            self.assertFalse(res_kill.get_json()["live_trading_armed"])
            self.assertFalse(bool(database.load_all_bot_settings(user_id=2).get("live_trading_armed")))
        finally:
            config.LIVE_TRADING_ARMED = orig_armed_global
            for k in ("emergency_stop", "trading_mode", "live_trading_armed", "chain_id", "contract_address"):
                if k in prev and prev[k] is not None:
                    database.save_bot_setting(k, prev[k], user_id=2)

    def test_v3_only_enforced_when_less_than_two_v3_quotes_and_gmx_excluded(self):
        """Verify LOW_FEE_V3_ONLY never falls back to *_V2 routes and excludes GMX/USDC when no V3-to-V3 route exists."""
        import app as app_mod
        import arbitrage as arb_mod

        prev = database.load_all_bot_settings(user_id=2)
        try:
            database.save_bot_setting("chain_id", 42161, user_id=2)
            database.save_bot_setting("low_fee_v3_only", True, user_id=2)
            database.save_bot_setting("pair_mode", "manual", user_id=2)
            database.save_bot_setting("symbol", "WETH/USDC", user_id=2)
            database.save_bot_setting("preferred_buy_dex", "SushiSwap_V2", user_id=2)
            database.save_bot_setting("preferred_sell_dex", "Uniswap_V2", user_id=2)
            arb_mod._MARKET_CACHE.clear()
            app_mod._LIVE_SPREADS_CACHE.clear()

            gas_ok = {"gas_price_gwei": 0.02, "gas_cost_usd": 0.010, "l2_gas_cost_usd": 0.010, "is_gas_acceptable": True}

            # 1. GMX/USDC with 1 V3 DEX + V2 DEX must NOT fall back to V2 route
            gmx_quotes = {
                "DeltaSwap_V2": {"dex": "DeltaSwap_V2", "spot_price": 6.65, "base_reserve": 500.0, "quote_reserve": 3325.0, "pool_tvl_usd": 6650.0, "fee_pct": 0.30, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 6.55, "base_reserve": 2000.0, "quote_reserve": 13100.0, "pool_tvl_usd": 26200.0, "fee_pct": 0.30, "fee_tier_bps": 3000, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            }
            with patch("arbitrage.get_all_dex_quotes", return_value=gmx_quotes), \
                 patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value=gas_ok), \
                 patch("arbitrage.is_v3_execution_ready", return_value=True):
                mkt_gmx = arb_mod.analyze_market(custom_amount=5.0, chain_id=42161, user_id=2, symbol="GMX/USDC", trading_mode="LIVE", scan_all_pairs=False)
                self.assertTrue(mkt_gmx["best_route"].get("no_v3_route"))
                self.assertEqual(mkt_gmx["best_route"]["buy_dex"], "")
                self.assertEqual(mkt_gmx["best_route"]["sell_dex"], "")

            # 2. WETH/USDC /api/market rejects SushiSwap_V2 -> Uniswap_V2 preferred route and returns pure V3-to-V3
            weth_quotes = {
                "SushiSwap_V2": {"dex": "SushiSwap_V2", "spot_price": 1450.0, "base_reserve": 500.0, "quote_reserve": 725_000.0, "pool_tvl_usd": 1_450_000.0, "fee_pct": 0.30, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                "Uniswap_V2": {"dex": "Uniswap_V2", "spot_price": 1475.0, "base_reserve": 500.0, "quote_reserve": 737_500.0, "pool_tvl_usd": 1_475_000.0, "fee_pct": 0.30, "is_v3": False, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 1465.0, "base_reserve": 500.0, "quote_reserve": 732_500.0, "pool_tvl_usd": 1_465_000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                "PancakeSwap_V3": {"dex": "PancakeSwap_V3", "spot_price": 1465.8, "base_reserve": 500.0, "quote_reserve": 732_900.0, "pool_tvl_usd": 1_465_800.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                "Camelot_V3": {"dex": "Camelot_V3", "spot_price": 1465.2, "base_reserve": 500.0, "quote_reserve": 732_600.0, "pool_tvl_usd": 1_465_200.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            }
            with patch("arbitrage.get_all_dex_quotes", return_value=weth_quotes), \
                 patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value=gas_ok), \
                 patch("arbitrage.is_v3_execution_ready", return_value=True):
                res_mkt = self.client.get("/api/market?chain_id=42161&symbol=WETH/USDC&amount=5")
                self.assertEqual(res_mkt.status_code, 200)
                br = res_mkt.get_json()["data"]["best_route"]
                self.assertFalse(br["buy_dex"].endswith("_V2"))
                self.assertFalse(br["sell_dex"].endswith("_V2"))
                self.assertIn(br["buy_dex"], ("Uniswap_V3", "PancakeSwap_V3", "Camelot_V3"))
                self.assertIn(br["sell_dex"], ("Uniswap_V3", "PancakeSwap_V3", "Camelot_V3"))

            # 3. /api/live-spreads omits GMX/USDC when no V3 route exists and keeps V3 required spread < 0.40%
            def _quotes_by_sym(amt, base_sym, quote_sym, **_kw):
                return gmx_quotes if base_sym == "GMX" else weth_quotes

            arb_mod._MARKET_CACHE.clear()
            app_mod._LIVE_SPREADS_CACHE.clear()
            with patch("arbitrage.get_all_dex_quotes", side_effect=_quotes_by_sym), \
                 patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value=gas_ok), \
                 patch("arbitrage.is_v3_execution_ready", return_value=True):
                ls = self.client.get("/api/live-spreads?amount=5").get_json()
            pairs_seen = [r["pair"] for r in ls["rows"]]
            self.assertNotIn("GMX/USDC", pairs_seen)
            for r in ls["rows"]:
                self.assertFalse(r["buy_dex"].endswith("_V2"), r)
                self.assertFalse(r["sell_dex"].endswith("_V2"), r)
                self.assertLess(float(r["break_even_pct"]), 0.40, r)
        finally:
            for k in ("chain_id", "low_fee_v3_only", "pair_mode", "symbol", "preferred_buy_dex", "preferred_sell_dex"):
                if k in prev and prev[k] is not None:
                    database.save_bot_setting(k, prev[k], user_id=2)

    def test_multicall3_chunking_bisect_and_non_poisoning_v3_cache(self):
        """Verify chunked Multicall3 splits large aggregate3 calls, bisects reverting chunks, and never caches transient reverse errors."""
        import dex_engine
        from web3 import Web3

        arb = config.CHAIN_REGISTRY[42161]
        v3_p = arb["v3_protocols"]
        mc_addr_l = dex_engine.MULTICALL3_ADDRESS.lower()
        usdc_addr = arb["tokens"]["USDC"]["address"].lower()
        usdt_addr = arb["tokens"]["USDT"]["address"].lower()
        sqrt_weth_3000 = int((3000.0 * (10 ** (6 - 18))) ** 0.5 * (2 ** 96))
        sqrt_stable_1 = int((1.0 * (10 ** (6 - 6))) ** 0.5 * (2 ** 96))

        def _pack_quoter(amount_out_raw: int, sqrt_after: int, ticks: int, gas_est: int) -> str:
            return "0x" + "".join([
                dex_engine.pad_uint256(amount_out_raw),
                dex_engine.pad_uint256(sqrt_after),
                dex_engine.pad_uint256(ticks),
                dex_engine.pad_uint256(gas_est),
            ])

        def _encode_mc_results(items):
            w3_i = Web3()
            return "0x" + w3_i.codec.encode(
                ["(bool,bytes)[]"],
                [[(bool(ok), bytes.fromhex(hx[2:] if hx.startswith("0x") else hx)) for ok, hx in items]],
            ).hex()

        chunk_sizes_seen = []
        pool_dummy = "0x1111111111111111111111111111111111111111"

        def _fake_chunked_mc_eth_call(to_addr, calldata, chain_id=None, **_kw):
            self.assertEqual(str(to_addr).lower(), mc_addr_l)
            raw = bytes.fromhex(calldata[10:])
            decoded_calls = Web3().codec.decode(["(address,bool,bytes)[]"], raw)[0]
            chunk_sizes_seen.append(len(decoded_calls))

            # Simulate an RPC gas-limit revert when chunk >= 10 and contains QuoterV2 calls
            # so _eth_call_multicall3_chunked MUST bisect and recover cleanly!
            has_quoter = any(Web3.to_checksum_address(c[0]).lower() in (
                v3_p["Uniswap_V3"]["quoter_v2"].lower(),
                v3_p["PancakeSwap_V3"]["quoter_v2"].lower(),
                v3_p["Camelot_V3"]["quoter_v2"].lower(),
            ) for c in decoded_calls)
            if has_quoter and len(decoded_calls) >= 10:
                return "0x"

            replies = []
            for tgt_addr, _allow_fail, inner_b in decoded_calls:
                inner_cd = "0x" + inner_b.hex()
                sel = inner_cd[:10].lower()
                if sel == dex_engine.SELECTOR_QUOTER_V2_SINGLE:  # Uni V3 / Pancake V3 QuoterV2
                    t_in = "0x" + inner_cd[10:74][-40:].lower()
                    t_out = "0x" + inner_cd[74:138][-40:].lower()
                    amt_in = int(inner_cd[138:202], 16)
                    if t_in in (usdc_addr, usdt_addr) and t_out in (usdc_addr, usdt_addr):
                        replies.append((True, _pack_quoter(int(amt_in * 0.9999), sqrt_stable_1, 1, 95_000)))
                    elif t_in in (usdc_addr, usdt_addr):
                        replies.append((True, _pack_quoter(int((amt_in / 1e6) / 3000.0 * 1e18), sqrt_weth_3000, 1, 95_000)))
                    else:
                        replies.append((True, _pack_quoter(int((amt_in / 1e18) * 2999.0 * 1e6), sqrt_weth_3000, 1, 95_000)))
                elif sel == dex_engine.SELECTOR_ALGEBRA_QUOTER_SINGLE:  # Camelot V3 QuoterV2
                    t_in = "0x" + inner_cd[10:74][-40:].lower()
                    t_out = "0x" + inner_cd[74:138][-40:].lower()
                    amt_in = int(inner_cd[138:202], 16)
                    if t_in in (usdc_addr, usdt_addr) and t_out in (usdc_addr, usdt_addr):
                        out_raw = int(amt_in * 1.0001)
                    elif t_in in (usdc_addr, usdt_addr):
                        out_raw = int((amt_in / 1e6) / 3002.0 * 1e18)
                    else:
                        out_raw = int((amt_in / 1e18) * 3001.0 * 1e6)
                    res_hex = "0x" + dex_engine.pad_uint256(out_raw) + dex_engine.pad_uint256(100)
                    replies.append((True, res_hex))
                elif sel in ("0x1698ee82", "0xd9a641e1"):  # getPool / poolByPair
                    replies.append((True, "0x" + dex_engine.pad_address(pool_dummy)))
                elif sel == dex_engine.SELECTOR_V3_POOL_LIQUIDITY:
                    replies.append((True, "0x" + dex_engine.pad_uint256(5_000_000_000_000)))
                elif sel == dex_engine.SELECTOR_ALGEBRA_GLOBAL_STATE:
                    replies.append((True, "0x" + dex_engine.pad_uint256(sqrt_weth_3000) + dex_engine.pad_uint256(0) + dex_engine.pad_uint256(250)))
                elif sel == "0x70a08231":  # balanceOf
                    replies.append((True, "0x" + dex_engine.pad_uint256(100_000 * 10**6)))
                else:
                    replies.append((False, "0x"))
            return _encode_mc_results(replies)

        prev_miss = dict(dex_engine._MISSING_PAIR_CACHE)
        try:
            dex_engine._MISSING_PAIR_CACHE.clear()
            with patch("dex_engine.eth_call", side_effect=_fake_chunked_mc_eth_call):
                res = dex_engine.fetch_all_quotes_multicall3(
                    5.0,
                    chain_id=42161,
                    trading_mode="LIVE",
                    pairs=["WETH/USDC", "WETH/USDT", "ARB/USDC", "USDC/USDT"],
                    include_v2=False,
                )
            self.assertIsInstance(res, dict)
            for p_str in ("WETH/USDC", "WETH/USDT", "ARB/USDC", "USDC/USDT"):
                self.assertIn(p_str, res)
                for v3_name in ("Uniswap_V3", "PancakeSwap_V3", "Camelot_V3"):
                    self.assertIn(v3_name, res[p_str], f"Missing {v3_name} on {p_str}")
            # Confirm chunking + bisection ran (both >=10 revert triggers and <10 recovered sub-chunks)
            self.assertTrue(any(sz >= 10 for sz in chunk_sizes_seen))
            self.assertTrue(any(sz < 10 for sz in chunk_sizes_seen))

            # Verify transient / reverse QuoterV2 reasons are never negative-cached
            self.assertFalse(dex_engine._is_cacheable_v3_rejection("reverse QuoterV2 missing"))
            self.assertFalse(dex_engine._is_cacheable_v3_rejection("reverse QuoterV2 reverted/empty"))
            self.assertFalse(dex_engine._is_cacheable_v3_rejection("HTTP 429 Too Many Requests"))
            self.assertFalse(dex_engine._is_cacheable_v3_rejection("empty/invalid QuoterV2 response", allow_empty_quoter=False))
            self.assertTrue(dex_engine._is_cacheable_v3_rejection("V3 factory pool=None"))
            self.assertTrue(dex_engine._is_cacheable_v3_rejection("zero active V3 pool liquidity (0x1234...)"))
        finally:
            dex_engine._MISSING_PAIR_CACHE.clear()
            dex_engine._MISSING_PAIR_CACHE.update(prev_miss)

    def test_auto_trader_evaluates_all_v3_pairs_and_fires_highest_net_profit(self):
        """Verify AUTO-BEST evaluates all V3-to-V3 pairs and executes the highest net_profit_usdt pair crossing $0.0003."""
        import app as app_mod
        import arbitrage as arb_mod

        uid = 2
        prev = database.load_all_bot_settings(user_id=uid)
        gas_ok = {"gas_price_gwei": 0.02, "gas_cost_usd": 0.0095, "l2_gas_cost_usd": 0.0095, "is_gas_acceptable": True}

        def _fake_quotes(amt, base_sym, quote_sym, **_kw):
            # Both WETH/USDC (+~$0.0006 net) and ARB/USDC (+~$0.004 net) cross $0.0003,
            # while USDC/USDT has lower spread (-$0.009). ARB/USDC has highest net_profit_usdt!
            if base_sym == "WETH" and quote_sym == "USDC":
                return {
                    "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 3000.0, "base_reserve": 500.0, "quote_reserve": 1_500_000.0, "pool_tvl_usd": 3_000_000.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                    "PancakeSwap_V3": {"dex": "PancakeSwap_V3", "spot_price": 3009.0, "base_reserve": 500.0, "quote_reserve": 1_504_500.0, "pool_tvl_usd": 3_009_000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                }
            if base_sym == "ARB" and quote_sym == "USDC":
                return {
                    "PancakeSwap_V3": {"dex": "PancakeSwap_V3", "spot_price": 0.2500, "base_reserve": 400_000.0, "quote_reserve": 100_000.0, "pool_tvl_usd": 200_000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                    "Camelot_V3": {"dex": "Camelot_V3", "spot_price": 0.2515, "base_reserve": 400_000.0, "quote_reserve": 100_600.0, "pool_tvl_usd": 201_200.0, "fee_pct": 0.025, "fee_tier_bps": 250, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                }
            if base_sym == "USDC" and quote_sym == "USDT":
                return {
                    "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 1.0000, "base_reserve": 2_000_000.0, "quote_reserve": 2_000_000.0, "pool_tvl_usd": 4_000_000.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                    "PancakeSwap_V3": {"dex": "PancakeSwap_V3", "spot_price": 1.0002, "base_reserve": 1_000_000.0, "quote_reserve": 1_000_200.0, "pool_tvl_usd": 2_000_400.0, "fee_pct": 0.01, "fee_tier_bps": 100, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                }
            return {
                "Uniswap_V3": {"dex": "Uniswap_V3", "spot_price": 3000.0, "base_reserve": 500.0, "quote_reserve": 1_500_000.0, "pool_tvl_usd": 3_000_000.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
                "PancakeSwap_V3": {"dex": "PancakeSwap_V3", "spot_price": 3000.5, "base_reserve": 500.0, "quote_reserve": 1_500_250.0, "pool_tvl_usd": 3_000_500.0, "fee_pct": 0.05, "fee_tier_bps": 500, "is_v3": True, "execution_status": "EXECUTABLE", "source": "on-chain-rpc"},
            }

        exec_calls = []

        def _fake_exec(market, custom_amount=None, is_manual=False, user_id=None, **_kw):
            exec_calls.append((market["best_route"]["token_pair"], float(market["best_route"]["net_profit_usdt"])))
            return {"success": True, "trade": {"tx_hash": "0x" + "a" * 64, "net_profit": float(market["best_route"]["net_profit_usdt"])}}

        try:
            database.save_bot_setting("chain_id", 42161, user_id=uid)
            database.save_bot_setting("pair_mode", "auto", user_id=uid)
            database.save_bot_setting("symbol", "USDC/USDT", user_id=uid)  # Even with stale stored symbol, AUTO-BEST scans all pairs
            database.save_bot_setting("low_fee_v3_only", True, user_id=uid)
            database.save_bot_setting("auto_trade", True, user_id=uid)
            database.save_bot_setting("trading_mode", "LIVE", user_id=uid)
            database.save_bot_setting("live_trading_armed", True, user_id=uid)
            database.save_bot_setting("emergency_stop", False, user_id=uid)
            database.save_bot_setting("trade_amount", 5.0, user_id=uid)
            database.save_bot_setting("max_trade_amount", 20.0, user_id=uid)
            database.save_bot_setting("min_profit", 0.0003, user_id=uid)
            database.save_bot_setting("min_net_profit_pct", 0.003, user_id=uid)
            database.save_bot_setting("min_pool_liquidity_usd", 5000.0, user_id=uid)
            database.save_bot_setting("wallet_address", "0x" + "1" * 40, user_id=uid)
            arb_mod._MARKET_CACHE.clear()
            app_mod._LIVE_SPREADS_CACHE.clear()

            funded_wb = {"is_connected": True, "wallet_address": "0x" + "1" * 40, "total_stable_usdt": 100.0, "eth": 0.05}
            with patch("app.get_auto_trade_enabled_users", return_value=[uid]), \
                 patch("app.get_wallet_balances", return_value=funded_wb), \
                 patch("arbitrage.get_all_dex_quotes", side_effect=_fake_quotes), \
                 patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value=gas_ok), \
                 patch("arbitrage.is_v3_execution_ready", return_value=True), \
                 patch("app.config.PRIVATE_KEY", "0x" + "1" * 64), \
                 patch("app.config.EMERGENCY_STOP", False), \
                 patch("app.execute_real_trade", side_effect=_fake_exec):
                cyc = app_mod.run_auto_trader_cycle()

            self.assertEqual(cyc["executed"], [uid])
            self.assertEqual(len(exec_calls), 1)
            self.assertEqual(exec_calls[0][0], "ARB/USDC")
            self.assertGreaterEqual(exec_calls[0][1], 0.0003)
        finally:
            arb_mod._MARKET_CACHE.clear()
            app_mod._LIVE_SPREADS_CACHE.clear()
            for k in (
                "chain_id", "pair_mode", "symbol", "low_fee_v3_only", "auto_trade",
                "trading_mode", "live_trading_armed", "emergency_stop", "trade_amount",
                "max_trade_amount", "min_profit", "min_net_profit_pct",
                "min_pool_liquidity_usd", "wallet_address",
            ):
                if k in prev and prev[k] is not None:
                    database.save_bot_setting(k, prev[k], user_id=uid)

    def test_dashboard_performance_cache_singleflight_wal_indexes_and_zero_flicker_js(self):
        """Verify 2s /api/live-spreads cache + singleflight concurrency guard, WAL + indexes in DB, and zero-flicker/AbortController JS guards."""
        import concurrent.futures
        import app as app_mod
        import database

        self.assertGreaterEqual(app_mod._LIVE_SPREADS_CACHE_TTL_SEC, 1.5)
        self.assertLessEqual(app_mod._LIVE_SPREADS_CACHE_TTL_SEC, 2.0)

        # 1. Singleflight concurrency check on /api/live-spreads: two concurrent polls share 1 backend evaluation batch
        app_mod._LIVE_SPREADS_CACHE.clear()
        call_counter = {"n": 0}
        cnt_lock = __import__("threading").Lock()

        def _slow_sample(**kwargs):
            sym = kwargs["symbol"]
            with cnt_lock:
                call_counter["n"] += 1
            time.sleep(0.08)
            return {
                "token_pair": sym,
                "best_route": {
                    "token_pair": sym,
                    "buy_dex": "Uniswap_V3",
                    "sell_dex": "PancakeSwap_V3",
                    "buy_price": 3000.0 if "WETH" in sym else 1.0,
                    "sell_price": 3001.0 if "WETH" in sym else 1.0005,
                    "spread_pct": 0.03,
                    "net_profit_usdt": -0.008,
                    "dex_fees_usdt": 0.001,
                    "gas_cost_usdt": 0.009,
                    "execution_status": "EXECUTABLE",
                },
            }

        try:
            with patch("arbitrage.analyze_market", side_effect=_slow_sample):
                def _hit():
                    with app_mod.app.test_client() as c:
                        return c.get("/api/live-spreads").get_json()

                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    r1, r2 = list(pool.map(lambda _: _hit(), range(2)))
            self.assertTrue(r1["success"] and r2["success"])
            self.assertEqual(call_counter["n"], 6)
            self.assertTrue(r1["cached"] or r2["cached"])
        finally:
            app_mod._LIVE_SPREADS_CACHE.clear()

        # 2. Database WAL mode and spread_logs_24h indexes check
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(config, "DATABASE_NAME", os.path.join(tmpdir, "wal_idx.db")):
            database.create_database()
            conn = database.get_connection()
            try:
                jm = conn.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(str(jm).lower(), "wal")
                idx_rows = conn.execute("PRAGMA index_list(spread_logs_24h)").fetchall()
                idx_names = {str(r["name"]) for r in idx_rows}
                for expected_idx in (
                    "idx_spread_logs_24h_epoch_sec",
                    "idx_spread_logs_24h_ist_date_id",
                    "idx_spread_logs_24h_ist_date_spread",
                    "idx_spread_logs_24h_ist_date_pair_id",
                    "idx_spread_logs_24h_ist_date_net",
                ):
                    self.assertIn(expected_idx, idx_names)
            finally:
                conn.close()

        # 3. Frontend JS AbortController + non-flicker DOM memoization + visibility throttling
        js_body = self.client.get("/static/app.js").get_data(as_text=True)
        self.assertIn("_setDomHtmlIfChanged", js_body)
        self.assertIn("spreadLogs:", js_body)
        self.assertIn("multiPair:", js_body)
        self.assertIn("document.hidden", js_body)
        self.assertIn("_lastChartRenderSignature", js_body)

    def test_wallet_balance_rpc_failover_and_stale_cache_resilience(self):
        """Verify multi-RPC failover, 60s last-known-good stale balance preservation, and auto-trader NO FUNDS glitch guard."""
        import app as app_mod
        import arbitrage as arb_mod
        import wallet_manager

        addr = "0x36df00000000000000000000000000000000195c"
        uid = 2
        prev = database.load_all_bot_settings(user_id=uid)
        with wallet_manager._BALANCE_CACHE_LOCK:
            prev_bc = dict(wallet_manager._BALANCE_CACHE)
            prev_lg = dict(wallet_manager._LAST_GOOD_BALANCE_CACHE)
        try:
            wallet_manager._BALANCE_CACHE.clear()
            wallet_manager._LAST_GOOD_BALANCE_CACHE.clear()

            # 1. Failover succeeds when primary RPC fails and fallback Arbitrum RPC succeeds
            endpoints = wallet_manager._get_rpc_endpoints_for_chain(42161)
            self.assertGreaterEqual(len(endpoints), 2)
            primary_url = endpoints[0]
            fallback_url = endpoints[1]

            class _FakeResp:
                def __init__(self, status_code, payload):
                    self.status_code = status_code
                    self._payload = payload

                def json(self):
                    return self._payload

            def _fake_post(url, json=None, **_kw):
                method = (json or {}).get("method")
                if url == primary_url:
                    raise TimeoutError("primary RPC timed out")
                if url == fallback_url:
                    if method == "eth_getBalance":
                        return _FakeResp(200, {"jsonrpc": "2.0", "id": 1, "result": hex(int(0.0016 * 1e18))})
                    # balanceOf -> USDC 11.215 * 1e6 = 11215000 (for all ERC20 in test -> only USDC matches 6 dec)
                    to_a = ((json or {}).get("params") or [{}])[0].get("to", "").lower()
                    usdc_a = config.CHAIN_REGISTRY[42161]["tokens"]["USDC"]["address"].lower()
                    val = 11_215_000 if to_a == usdc_a else 0
                    return _FakeResp(200, {"jsonrpc": "2.0", "id": 1, "result": "0x" + f"{val:064x}"})
                return _FakeResp(503, {"error": "unavailable"})

            with patch("dex_engine._rpc_session") as mock_sess, \
                 patch("dex_engine._HAS_REQUESTS", True):
                mock_sess.post.side_effect = _fake_post
                bal = wallet_manager.get_wallet_balances(wallet_address=addr, chain_id=42161, force_refresh=True)

            self.assertTrue(bal["is_connected"])
            self.assertFalse(bal["stale"])
            self.assertFalse(bal["rpc_error"])
            self.assertAlmostEqual(bal["eth"], 0.0016, places=6)
            self.assertAlmostEqual(bal["usdc"], 11.215, places=3)

            # 2. When ALL RPCs transiently fail afterwards, 60s last-known-good balance is preserved with stale=True (NOT 0.0!)
            with patch.object(wallet_manager, "_BALANCE_CACHE", {}), \
                 patch("wallet_manager._rpc_call_with_failover", return_value=(False, None, None)):
                stale_bal = wallet_manager.get_wallet_balances(wallet_address=addr, chain_id=42161, force_refresh=True)

            self.assertTrue(stale_bal["stale"])
            self.assertTrue(stale_bal["rpc_error"])
            self.assertEqual(stale_bal["source"], "cached-stale-rpc")
            self.assertAlmostEqual(stale_bal["eth"], 0.0016, places=6)
            self.assertAlmostEqual(stale_bal["usdc"], 11.215, places=3)

            # 3. Cold RPC failure (no prior cache) emits RPC_RETRY instead of false NO FUNDS (0.000000 ETH)
            wallet_manager._BALANCE_CACHE.clear()
            wallet_manager._LAST_GOOD_BALANCE_CACHE.clear()
            database.save_bot_setting("chain_id", 42161, user_id=uid)
            database.save_bot_setting("auto_trade", True, user_id=uid)
            database.save_bot_setting("trading_mode", "LIVE", user_id=uid)
            database.save_bot_setting("live_trading_armed", True, user_id=uid)
            database.save_bot_setting("emergency_stop", False, user_id=uid)
            database.save_bot_setting("wallet_address", addr, user_id=uid)
            cold_rpc_err = {
                "is_connected": True, "wallet_address": addr, "eth": 0.0, "total_stable_usdt": 0.0,
                "stale": True, "rpc_error": True, "source": "rpc-error", "failed_legs": ["eth", "usdt", "usdc"],
            }
            with patch("app.get_auto_trade_enabled_users", return_value=[uid]), \
                 patch("app.get_wallet_balances", return_value=cold_rpc_err), \
                 patch("app.config.EMERGENCY_STOP", False):
                cyc = app_mod.run_auto_trader_cycle()
            self.assertEqual(cyc["skipped"], [(uid, "RPC_BALANCE_RETRY")])
            st_det = app_mod.user_auto_trader_details.get(uid, {})
            self.assertEqual(st_det.get("status_code"), "RPC_RETRY")

            # 4. Frontend JS preserves last-known-good balances and avoids NO FUNDS 0.000000 flash
            js_body = self.client.get("/static/app.js").get_data(as_text=True)
            self.assertIn("_lastGoodClientWalletBalances", js_body)
            self.assertIn("_mmProviderRequestWithRetry", js_body)
            self.assertIn("_lastKnownFundedWallet", js_body)
            self.assertIn("isTransientZeroFlash", js_body)
        finally:
            with wallet_manager._BALANCE_CACHE_LOCK:
                wallet_manager._BALANCE_CACHE.clear()
                wallet_manager._BALANCE_CACHE.update(prev_bc)
                wallet_manager._LAST_GOOD_BALANCE_CACHE.clear()
                wallet_manager._LAST_GOOD_BALANCE_CACHE.update(prev_lg)
            arb_mod._MARKET_CACHE.clear()
            for k in ("chain_id", "auto_trade", "trading_mode", "live_trading_armed", "emergency_stop", "wallet_address"):
                if k in prev and prev[k] is not None:
                    database.save_bot_setting(k, prev[k], user_id=uid)


if __name__ == "__main__":
    unittest.main()

