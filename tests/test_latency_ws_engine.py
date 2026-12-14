"""Regression tests for Arbitrum WebSocket V3 Swap event listener, hot-path caches, and millisecond spread checks."""
import json
import math
import os
import sys
import time
import unittest
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from eth_account import Account

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import arbitrage
import config
import dex_engine
import live_executor


def _encode_v3_swap_data(amount0: int, amount1: int, sqrt_price_x96: int, liquidity: int, tick: int, extra_pancake: bool = False) -> str:
    def _s256(val: int) -> str:
        return format(val & ((1 << 256) - 1), "064x")

    words = [
        _s256(amount0),
        _s256(amount1),
        dex_engine.pad_uint256(sqrt_price_x96),
        dex_engine.pad_uint256(liquidity),
        _s256(tick),
    ]
    if extra_pancake:
        words.extend([dex_engine.pad_uint256(0), dex_engine.pad_uint256(0)])
    return "0x" + "".join(words)


class TestLatencyWebSocketAndHotPath(unittest.TestCase):
    def setUp(self):
        dex_engine.clear_live_v3_swap_quotes()
        dex_engine.reset_hot_path_tx_cache()
        live_executor.reset_hot_wallet_caches()
        arbitrage._MARKET_CACHE.clear()
        arbitrage._IN_MEMORY_PAIR_QUOTES.clear()
        arbitrage._LAST_EVENT_EXEC_TS.clear()

    def tearDown(self):
        dex_engine.stop_arbitrum_swap_listener(timeout=1.0)
        dex_engine.stop_hot_path_refresher(timeout=1.0)

    def test_arbitrum_ws_url_derivation_and_priority_fee_default(self):
        with patch.dict(os.environ, {"ARBITRUM_WS_RPC_URL": "", "ARBITRUM_RPC_URL": "https://arb-mainnet.g.alchemy.com/v2/demo123"}, clear=False):
            self.assertEqual(
                config.resolve_arbitrum_ws_rpc_url(ws_rpc_url=""),
                "wss://arb-mainnet.g.alchemy.com/v2/demo123",
            )
        with patch.dict(os.environ, {"ARBITRUM_WS_RPC_URL": "", "ARBITRUM_RPC_URL": "https://arbitrum-mainnet.infura.io/v3/keyabc"}, clear=False):
            self.assertEqual(
                config.resolve_arbitrum_ws_rpc_url(ws_rpc_url=""),
                "wss://arbitrum-mainnet.infura.io/ws/v3/keyabc",
            )
        with patch.dict(os.environ, {"ARBITRUM_WS_RPC_URL": "", "ARBITRUM_RPC_URL": "https://arb1.arbitrum.io/rpc"}, clear=False):
            self.assertEqual(
                config.resolve_arbitrum_ws_rpc_url(ws_rpc_url=""),
                "wss://arbitrum-one-rpc.publicnode.com",
            )
        self.assertEqual(
            config.resolve_arbitrum_ws_rpc_url(ws_rpc_url="wss://custom-arb.example/ws"),
            "wss://custom-arb.example/ws",
        )
        with patch.dict(os.environ, {"ARBITRUM_PRIORITY_FEE_GWEI": ""}, clear=False):
            self.assertAlmostEqual(float(config.ARBITRUM_PRIORITY_FEE_GWEI), 0.005, places=6)
            self.assertEqual(config.get_arbitrum_priority_fee_wei(42161), 5_000_000)
        with patch.dict(os.environ, {"ARBITRUM_PRIORITY_FEE_GWEI": "0.012"}, clear=False):
            self.assertEqual(config.get_arbitrum_priority_fee_wei(42161), 12_000_000)

    def test_v3_swap_subscription_decode_and_event_driven_spread_check(self):
        arb = config.CHAIN_REGISTRY[42161]
        weth_addr = arb["tokens"]["WETH"]["address"]
        usdc_addr = arb["tokens"]["USDC"]["address"]
        uni_pool = "0xC31E54c7a869B9FcBEcc14363CF510d1c41fa443"

        pool_map = {
            uni_pool.lower(): {
                "address": uni_pool,
                "chain_id": 42161,
                "dex": "Uniswap_V3",
                "pair": "WETH/USDC",
                "base_sym": "WETH",
                "quote_sym": "USDC",
                "base_addr": weth_addr,
                "quote_addr": usdc_addr,
                "base_dec": 18,
                "quote_dec": 6,
                "fee_tier": 500,
                "quoter_v2": arb["v3_protocols"]["Uniswap_V3"]["quoter_v2"],
                "swap_router": arb["v3_protocols"]["Uniswap_V3"]["swap_router"],
            }
        }

        # Seed opposing DEX quote in memory (PancakeSwap_V3 at $3030 WETH/USDC, 0.05% fee)
        arbitrage.seed_in_memory_pair_quotes(
            42161,
            "WETH/USDC",
            {
                "PancakeSwap_V3": {
                    "dex": "PancakeSwap_V3",
                    "spot_price": 3030.0,
                    "buy_price": 3031.5,
                    "sell_price": 3028.5,
                    "base_reserve": 1000.0,
                    "quote_reserve": 3_030_000.0,
                    "fee_pct": 0.05,
                    "fee_tier_bps": 500,
                    "is_v3": True,
                    "execution_status": "EXECUTABLE",
                    "source": "on-chain-rpc",
                }
            },
        )
        arbitrage._MARKET_CACHE["42161_LIVE_stale"] = (time.time(), {"stale": True})

        triggered_results = []

        def _on_swap(ev):
            res = arbitrage.trigger_event_driven_arbitrage_check(
                ev,
                auto_execute=False,
                trading_mode="LIVE",
                trade_amount=5.0,
            )
            triggered_results.append(res)

        listener = dex_engine.ArbitrumSwapStreamListener(
            chain_id=42161,
            ws_url="wss://arb-mainnet.g.alchemy.com/v2/demo",
            on_swap=_on_swap,
            pool_map=pool_map,
        )
        sub_payload = listener.build_subscribe_payload()
        self.assertEqual(sub_payload["method"], "eth_subscribe")
        self.assertIn(uni_pool, sub_payload["params"][1]["address"])
        self.assertIn(dex_engine.TOPIC_UNISWAP_V3_SWAP, sub_payload["params"][1]["topics"][0])
        self.assertIn(dex_engine.TOPIC_PANCAKESWAP_V3_SWAP, sub_payload["params"][1]["topics"][0])

        # Price WETH/USDC = 2990.0 (WETH is token0 < USDC token1, dec0=18 dec1=6)
        sqrt_2990 = int(math.sqrt(2990.0 * (10 ** (6 - 18))) * (1 << 96))
        ws_msg = json.dumps({
            "jsonrpc": "2.0",
            "method": "eth_subscription",
            "params": {
                "subscription": "0xsub1",
                "result": {
                    "address": uni_pool,
                    "topics": [dex_engine.TOPIC_UNISWAP_V3_SWAP],
                    "data": _encode_v3_swap_data(-10**18, 2990 * 10**6, sqrt_2990, 50_000_000, -196200),
                    "blockNumber": hex(250_000_001),
                    "transactionHash": "0x" + "a" * 64,
                },
            },
        })

        with patch("dex_engine.is_contract_v3_capable", return_value=True), \
             patch("arbitrage.is_v3_execution_ready", return_value=True), \
             patch("dex_engine.get_gas_price", return_value=(23_000_000, 0.023)):
            ev = listener.handle_ws_message(ws_msg)

        self.assertIsNotNone(ev)
        self.assertEqual(ev["pair"], "WETH/USDC")
        self.assertEqual(ev["dex"], "Uniswap_V3")
        self.assertAlmostEqual(ev["spot_price"], 2990.0, delta=0.5)
        self.assertNotIn("42161_LIVE_stale", arbitrage._MARKET_CACHE)
        self.assertEqual(len(triggered_results), 1)
        chk = triggered_results[0]
        self.assertTrue(chk["triggered"])
        self.assertLess(chk["latency_ms"], 100.0)
        self.assertEqual(chk["best_route"]["buy_dex"], "Uniswap_V3")
        self.assertEqual(chk["best_route"]["sell_dex"], "PancakeSwap_V3")
        self.assertGreater(chk["net_profit_usdt"], 0.005)

    def test_ws_disconnect_triggers_exponential_backoff_http_fallback_and_recovers(self):
        arb = config.CHAIN_REGISTRY[42161]
        uni_pool = "0xC31E54c7a869B9FcBEcc14363CF510d1c41fa443"
        pool_map = {
            uni_pool.lower(): {
                "address": uni_pool,
                "chain_id": 42161,
                "dex": "PancakeSwap_V3",
                "pair": "WETH/USDC",
                "base_sym": "WETH",
                "quote_sym": "USDC",
                "base_addr": arb["tokens"]["WETH"]["address"],
                "quote_addr": arb["tokens"]["USDC"]["address"],
                "base_dec": 18,
                "quote_dec": 6,
                "fee_tier": 100,
            }
        }
        attempts = {"n": 0}
        seen_events = []

        @contextmanager
        def _flaky_ws_connect(_url):
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise ConnectionError("simulated ws disconnect")

            class _FakeWS:
                def __init__(self):
                    self.sent = []
                    self._delivered = False

                def send(self, payload):
                    self.sent.append(payload)

                def recv(self, timeout=None):
                    if not self._delivered:
                        self._delivered = True
                        sq = int(math.sqrt(3010.0 * (10 ** (6 - 18))) * (1 << 96))
                        return json.dumps({
                            "jsonrpc": "2.0",
                            "method": "eth_subscription",
                            "params": {
                                "subscription": "0x1",
                                "result": {
                                    "address": uni_pool,
                                    "topics": [dex_engine.TOPIC_PANCAKESWAP_V3_SWAP],
                                    "data": _encode_v3_swap_data(-10**18, 3010 * 10**6, sq, 1000, 0, extra_pancake=True),
                                    "blockNumber": hex(250_000_010),
                                },
                            },
                        })
                    time.sleep(0.05)
                    raise ConnectionError("done")

            yield _FakeWS()

        http_poll_logs = []

        def _fake_http_poll(from_blk, addrs):
            http_poll_logs.append((from_blk, list(addrs)))
            return []

        listener = dex_engine.ArbitrumSwapStreamListener(
            chain_id=42161,
            ws_url="wss://arb-mainnet.g.alchemy.com/v2/demo",
            on_swap=seen_events.append,
            pool_map=pool_map,
            base_backoff_sec=0.05,
            max_backoff_sec=0.4,
            http_poll_interval_sec=0.05,
            http_fallback_fetch_fn=_fake_http_poll,
            ws_connect_fn=_flaky_ws_connect,
        )
        self.assertEqual(listener.next_backoff_seconds(0), 0.05)
        self.assertEqual(listener.next_backoff_seconds(1), 0.10)
        self.assertEqual(listener.next_backoff_seconds(2), 0.20)
        self.assertEqual(listener.next_backoff_seconds(5), 0.40)

        listener.start()
        deadline = time.time() + 3.0
        while time.time() < deadline and (len(seen_events) == 0 or len(http_poll_logs) == 0):
            time.sleep(0.03)
        listener.stop(timeout=1.5)

        st = listener.get_status()
        self.assertGreaterEqual(st["reconnect_attempts"], 2)
        self.assertGreaterEqual(st["http_fallback_polls"], 1)
        self.assertGreaterEqual(len(seen_events), 1)
        self.assertEqual(seen_events[0]["dex"], "PancakeSwap_V3")

    def test_hot_path_nonce_base_fee_cache_fast_sign_and_nonce_error_reconciliation(self):
        acct = Account.create()
        cache = dex_engine.get_hot_path_tx_cache()
        nonce_rpc_calls = {"count": 0}
        fee_rpc_calls = {"count": 0}

        def _fetch_nonce(addr, cid):
            nonce_rpc_calls["count"] += 1
            return 10 + nonce_rpc_calls["count"]

        def _fetch_fee(cid):
            fee_rpc_calls["count"] += 1
            return 25_000_000  # 0.025 Gwei

        # Prime via background refresher once, then verify <5ms local signing with ZERO extra RPC calls
        cache.prime_nonce(acct.address, 42161, 42)
        cache.prime_base_fee(42161, 20_000_000)

        signed_info = cache.sign_transaction_hot_path(
            {
                "to": "0x64575d8b02aE847A07ff477B3027b0A1FAf0b563",
                "value": 0,
                "data": "0x",
                "gas": 220_000,
                "chainId": 42161,
            },
            private_key=acct.key.hex(),
            chain_id=42161,
            nonce_fetch_fn=_fetch_nonce,
            fee_fetch_fn=_fetch_fee,
        )
        self.assertEqual(nonce_rpc_calls["count"], 0)
        self.assertEqual(fee_rpc_calls["count"], 0)
        self.assertEqual(signed_info["nonce"], 42)
        self.assertEqual(signed_info["maxPriorityFeePerGas"], 5_000_000)
        self.assertEqual(signed_info["maxFeePerGas"], 20_000_000 * 2 + 5_000_000)
        self.assertLess(signed_info["sign_ms"], 25.0)

        # Reserved nonce advanced automatically to 43 for burst tx
        self.assertEqual(cache.get_cached_nonce(acct.address, 42161, fetch_fn=_fetch_nonce), 43)
        self.assertEqual(nonce_rpc_calls["count"], 0)

        # Reconcile on nonce error resyncs from pending RPC count
        self.assertTrue(dex_engine.is_nonce_error("RPC Error: nonce too low"))
        reconciled = cache.reconcile_nonce_on_error(acct.address, 42161, fetch_fn=_fetch_nonce)
        self.assertEqual(reconciled, 11)
        self.assertEqual(nonce_rpc_calls["count"], 1)

        # Background refresher updates baseFeePerGas & nonce cleanly
        cache.clear()
        started = cache.start_refresher(
            address=acct.address,
            chain_id=42161,
            interval_sec=0.05,
            nonce_fetch_fn=_fetch_nonce,
            fee_fetch_fn=_fetch_fee,
        )
        self.assertTrue(started)
        time.sleep(0.12)
        cache.stop_refresher(timeout=1.0)
        self.assertGreaterEqual(fee_rpc_calls["count"], 1)
        self.assertGreaterEqual(nonce_rpc_calls["count"], 1)

    def test_event_driven_guards_enforce_min_profit_price_impact_and_nonce_recovery(self):
        # 1. Below LIVE_MIN_NET_PROFIT_USDT -> rejected
        ev_low = {
            "chain_id": 42161,
            "pair": "USDC/USDT",
            "dex": "Uniswap_V3",
            "received_perf_ms": time.perf_counter() * 1000.0,
            "quote": {
                "dex": "Uniswap_V3",
                "spot_price": 1.0000,
                "buy_price": 1.0001,
                "sell_price": 0.9999,
                "base_reserve": 5_000_000.0,
                "quote_reserve": 5_000_000.0,
                "fee_pct": 0.01,
                "fee_tier_bps": 100,
                "is_v3": True,
                "execution_status": "EXECUTABLE",
                "source": "wss-swap-event",
            },
        }
        other_q = {
            "PancakeSwap_V3": {
                "dex": "PancakeSwap_V3",
                "spot_price": 1.0002,
                "buy_price": 1.0003,
                "sell_price": 1.0001,
                "base_reserve": 5_000_000.0,
                "quote_reserve": 5_000_000.0,
                "fee_pct": 0.01,
                "fee_tier_bps": 100,
                "is_v3": True,
                "execution_status": "EXECUTABLE",
                "source": "on-chain-rpc",
            }
        }
        with patch("dex_engine.is_contract_v3_capable", return_value=True), \
             patch("arbitrage.is_v3_execution_ready", return_value=True), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.02, "gas_cost_usd": 0.009, "l2_gas_cost_usd": 0.008, "is_gas_acceptable": True}), \
             patch("arbitrage.execute_real_trade") as mock_exec:
            res_low = arbitrage.trigger_event_driven_arbitrage_check(
                ev_low, auto_execute=True, trading_mode="LIVE", trade_amount=5.0, base_quotes=other_q
            )
            self.assertFalse(res_low["executed"])
            self.assertEqual(res_low["reason"], "BELOW_LIVE_MIN_NET_PROFIT_USDT")
            mock_exec.assert_not_called()

        # 2. High price impact > MAX_PRICE_IMPACT_PCT -> rejected even with wide spread
        ev_high_impact = {
            "chain_id": 42161,
            "pair": "ARB/USDC",
            "dex": "Uniswap_V3",
            "received_perf_ms": time.perf_counter() * 1000.0,
            "quote": {
                "dex": "Uniswap_V3",
                "spot_price": 1.00,
                "buy_price": 1.01,
                "sell_price": 0.99,
                "base_reserve": 200.0,  # $5 causes > 2.5% constant-product price impact
                "quote_reserve": 200.0,
                "fee_pct": 0.01,
                "fee_tier_bps": 100,
                "is_v3": True,
                "execution_status": "EXECUTABLE",
                "source": "wss-swap-event",
            },
        }
        other_arb_q = {
            "PancakeSwap_V3": {
                "dex": "PancakeSwap_V3",
                "spot_price": 1.04,
                "buy_price": 1.041,
                "sell_price": 1.039,
                "base_reserve": 500_000.0,
                "quote_reserve": 520_000.0,
                "fee_pct": 0.01,
                "fee_tier_bps": 100,
                "is_v3": True,
                "execution_status": "EXECUTABLE",
                "source": "on-chain-rpc",
            }
        }
        with patch("dex_engine.is_contract_v3_capable", return_value=True), \
             patch("arbitrage.is_v3_execution_ready", return_value=True), \
             patch("arbitrage.estimate_arbitrage_gas_cost_usd", return_value={"gas_price_gwei": 0.02, "gas_cost_usd": 0.009, "l2_gas_cost_usd": 0.008, "is_gas_acceptable": True}), \
             patch("arbitrage.execute_real_trade") as mock_exec:
            res_imp = arbitrage.trigger_event_driven_arbitrage_check(
                ev_high_impact, auto_execute=True, trading_mode="LIVE", trade_amount=5.0, base_quotes=other_arb_q
            )
            self.assertFalse(res_imp["executed"])
            self.assertEqual(res_imp["reason"], "PRICE_IMPACT_EXCEEDED")
            mock_exec.assert_not_called()

        # 3. Verify live_executor nonce-too-low recovery & ARBITRUM_PRIORITY_FEE_GWEI=0.005 on 42161
        test_acct = Account.create()
        mock_w3 = MagicMock()
        mock_w3.eth.chain_id = 42161
        mock_w3.eth.get_balance.return_value = int(0.01 * 1e18)
        mock_w3.eth.get_transaction_count.side_effect = [7, 8]
        mock_w3.eth.get_block.return_value = {"baseFeePerGas": 20_000_000}
        mock_w3.eth.send_raw_transaction.side_effect = [RuntimeError("nonce too low"), b"\xcd" * 32]
        mock_w3.eth.wait_for_transaction_receipt.return_value = {
            "status": 1, "blockNumber": 999, "gasUsed": 210_000, "effectiveGasPrice": 25_000_000,
        }
        mock_contract = MagicMock()
        mock_contract.functions.balanceOf.side_effect = lambda h: MagicMock(
            call=MagicMock(return_value=int(100 * 1e6) if str(h).lower() == test_acct.address.lower() else 0)
        )
        mock_contract.functions.allowance.return_value.call.return_value = int(500 * 1e6)
        mock_contract.functions.simulateArbitrage.return_value.call.return_value = (True, int(0.15 * 1e6), int(0.002 * 1e18), int(5.15 * 1e6))
        mock_contract.functions.executeArbitrage.return_value.estimate_gas.return_value = 210_000
        seen_built = []

        def _build_tx(tx_p):
            seen_built.append(dict(tx_p))
            return {
                "to": "0x" + "1" * 40, "value": 0, "data": b"", "nonce": tx_p["nonce"],
                "gas": tx_p["gas"], "maxFeePerGas": tx_p["maxFeePerGas"],
                "maxPriorityFeePerGas": tx_p["maxPriorityFeePerGas"], "chainId": 42161,
            }

        mock_contract.functions.executeArbitrage.return_value.build_transaction.side_effect = _build_tx
        mock_ev_inst = MagicMock()
        mock_ev_inst.process_receipt.return_value = [{"args": {"netProfit": int(0.12 * 1e6)}}]
        mock_contract.events.ArbitrageExecuted.return_value = mock_ev_inst
        mock_w3.eth.contract.return_value = mock_contract

        hot_plan = {
            "user_id": 0, "chain_id": 42161, "buy_dex": "Uniswap_V2", "sell_dex": "SushiSwap_V2",
            "token_pair": "WETH/USDC", "amount_in": 5.0, "buy_price": 3000.0,
            "eth_price_usdt": 3000.0, "gas_cost_usdt": 0.005, "trading_mode": "LIVE",
            "live_trading_armed": True, "contract_address": "0x" + "9" * 40,
        }
        with patch("live_executor.get_w3", return_value=mock_w3), \
             patch.object(config, "EMERGENCY_STOP", False), \
             patch.object(config, "LIVE_TRADING_ARMED", True), \
             patch.object(config, "TRADING_MODE", "LIVE"), \
             patch.object(config, "PRIVATE_KEY", test_acct.key.hex()), \
             patch.object(config, "WALLET_ADDRESS", ""), \
             patch("arbitrage.daily_loss_limit_reached", return_value=False):
            r_rec = live_executor.execute_live(hot_plan)

        self.assertTrue(r_rec["success"])
        self.assertEqual([b["nonce"] for b in seen_built], [7, 8])
        self.assertEqual(seen_built[0]["maxPriorityFeePerGas"], 5_000_000)


if __name__ == "__main__":
    unittest.main()
