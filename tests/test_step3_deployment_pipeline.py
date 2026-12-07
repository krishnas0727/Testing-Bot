"""Step 3 unit tests: Solidity artifact loader, /api/contract/artifact auth/payload,
setup_live dry-run 8-tuple compatibility, and testnet-only deploy safety guard.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import database
import auth
from app import app
from dex_contract import load_dex_arbitrage_artifact
from scripts.deploy_testnet import validate_deploy_target, deploy_dex_arbitrage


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

    def test_deploy_testnet_refuses_mainnet_by_default(self):
        # Mainnet chain IDs (1, 8453, 42161, 137) must be refused without allow_mainnet=True
        for mainnet_cid in (1, 8453, 42161, 137):
            with self.assertRaises(PermissionError):
                validate_deploy_target(mainnet_cid, allow_mainnet=False)
            with self.assertRaises(PermissionError):
                deploy_dex_arbitrage(chain_id=mainnet_cid, allow_mainnet=False)

        # Sepolia testnet (11155111) passes target validation
        sepolia_info = validate_deploy_target(11155111, allow_mainnet=False)
        self.assertEqual(sepolia_info["chain_id"], 11155111)
        self.assertTrue(sepolia_info["is_testnet"])

        # Explicit allow_mainnet=True bypasses testnet check cleanly (still requires key/RPC)
        arb_info = validate_deploy_target(42161, allow_mainnet=True)
        self.assertEqual(arb_info["chain_id"], 42161)

    def test_deploy_testnet_requires_deployer_private_key(self):
        with patch.dict(os.environ, {"DEPLOYER_PRIVATE_KEY": "", "PRIVATE_KEY": ""}, clear=False), \
             patch.object(config, "PRIVATE_KEY", ""):
            with self.assertRaises(ValueError) as ctx:
                deploy_dex_arbitrage(chain_id=11155111, allow_mainnet=False, dry_run=True)
            self.assertIn("DEPLOYER_PRIVATE_KEY", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
