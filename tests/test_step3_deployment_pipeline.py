"""Step 3 unit tests: Solidity artifact loader, /api/contract/artifact auth/payload,
and mainnet-vs-testnet + private-key execution safety guards.
"""

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import database
import auth
import dex_engine
from app import app
from dex_contract import load_dex_arbitrage_artifact


class Step3DeploymentPipelineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = database.DATABASE_NAME
        self._orig_cfg_db = config.DATABASE_NAME
        tmp_db = os.path.join(self._tmp.name, "test_step3.db")
        database.DATABASE_NAME = tmp_db
        config.DATABASE_NAME = tmp_db
        database.create_database()
        self.user = database.register_user_atomic("step3_user", "step3@test.local", auth.hash_password("StrongPass123!"))
        self.uid = self.user["id"]
        self.raw_token, _ = auth.create_test_session_headers(user_id=self.uid)
        self.client = app.test_client()

    def tearDown(self):
        database.DATABASE_NAME = self._orig_db
        config.DATABASE_NAME = self._orig_cfg_db
        self._tmp.cleanup()

    def test_load_dex_arbitrage_artifact_returns_valid_abi_and_bytecode(self):
        art = load_dex_arbitrage_artifact()
        self.assertEqual(art["contractName"], "DexArbitrage")
        self.assertIsInstance(art["abi"], list)
        self.assertGreater(len(art["abi"]), 0)
        fn_names = {entry.get("name") for entry in art["abi"] if entry.get("type") == "function"}
        self.assertIn("executeArbitrage", fn_names)
        self.assertIn("simulateArbitrage", fn_names)
        self.assertIn("owner", fn_names)
        self.assertTrue(art["bytecode"].startswith("0x"))
        self.assertGreater(len(art["bytecode"]), 100)
        self.assertTrue(len(art["sourceHash"]) == 64)

        # Missing file raises clean FileNotFoundError
        with self.assertRaises(FileNotFoundError):
            load_dex_arbitrage_artifact(os.path.join(self._tmp.name, "missing.json"))

    def test_contract_artifact_endpoint_requires_auth_and_returns_compiled_payload(self):
        # Unauthenticated request rejected with 401
        res_unauth = self.client.get("/api/contract/artifact")
        self.assertEqual(res_unauth.status_code, 401)

        # Authenticated session receives ABI & bytecode
        cookie_name = getattr(config, "SESSION_COOKIE_NAME", "session_id")
        self.client.set_cookie(cookie_name, self.raw_token)
        res_auth = self.client.get("/api/contract/artifact")
        self.assertEqual(res_auth.status_code, 200)
        data = res_auth.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["contractName"], "DexArbitrage")
        self.assertIsInstance(data["abi"], list)
        self.assertGreater(len(data["abi"]), 0)
        self.assertTrue(data["bytecode"].startswith("0x"))
        self.assertEqual(len(data["sourceHash"]), 64)

    def test_mainnet_vs_testnet_mode_chain_guard_fails_closed(self):
        database.save_bot_setting("emergency_stop", False, user_id=self.uid)
        database.save_bot_setting("live_trading_armed", True, user_id=self.uid)
        for mainnet_cid in (1, 8453, 42161, 137):
            self.assertFalse(config.is_chain_testnet(mainnet_cid))
            res_mismatch = dex_engine.execute_atomic_trade({
                "user_id": self.uid,
                "chain_id": mainnet_cid,
                "trading_mode": "TESTNET",
                "buy_dex": "Uniswap_V2",
                "sell_dex": "SushiSwap_V2" if mainnet_cid != 84532 else "Uniswap_V2",
                "amount_in": 5.0,
            })
            self.assertFalse(res_mismatch["success"])
        self.assertTrue(config.is_chain_testnet(11155111))

    def test_live_execution_requires_signer_when_unsigned_not_allowed(self):
        database.save_bot_setting("emergency_stop", False, user_id=self.uid)
        database.save_bot_setting("live_trading_armed", True, user_id=self.uid)
        with patch.object(config, "PRIVATE_KEY", ""):
            res = dex_engine.execute_atomic_trade({
                "user_id": self.uid,
                "chain_id": 42161,
                "trading_mode": "LIVE",
                "buy_dex": "Uniswap_V2",
                "sell_dex": "SushiSwap_V2",
                "amount_in": 5.0,
            })
        self.assertFalse(res["success"])
        self.assertEqual(res["status"], "LIVE_SIGNER_REQUIRED")


if __name__ == "__main__":
    unittest.main()
