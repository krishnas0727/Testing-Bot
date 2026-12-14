import json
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
        with patch("dex_engine.rpc_call", return_value=mock_receipt):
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
                    self.assertIn("status", row)
                    self.assertIn("->", row["route"])
                    self.assertGreater(row["buy_price"], 0.0)
                    self.assertGreater(row["sell_price"], 0.0)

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
            self.assertEqual(html_body.count("<canvas"), 1)
            self.assertIn("Buy Price", html_body)
            self.assertIn("Sell Price", html_body)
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
            self.assertIn("MAX_SPREAD_HISTORY = 30", js_body)
            self.assertIn("Profit Target Threshold (0.33%)", js_body)
            self.assertIn("syncActivePairIndicators", js_body)
            self.assertIn("AUTO-BEST", js_body)
        finally:
            app_mod._LIVE_SPREADS_CACHE.clear()


if __name__ == "__main__":
    unittest.main()

