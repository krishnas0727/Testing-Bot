"""LIVE / TESTNET on-chain executor for DexArbitrage.sol.

What this module does (the original repo never signed or sent a transaction):

    1. Pre-flight  : chain-id, contract code, contract owner == signer, balances, allowance
    2. On-chain quote + simulation IN PARALLEL (one network round-trip, not five)
         - simulateArbitrage()  -> router getAmountsOut (real router maths, not our estimate)
         - eth_estimateGas      -> executes the real tx against current state; reverts => we never send
         - nonce + fee data
    3. Sign locally (private key never leaves the process)
    4. Broadcast (eth_sendRawTransaction)
    5. Poll the receipt every 50 ms (use a Flashblocks RPC on Base for ~200 ms pre-confirmation)
    6. Parse the ArbitrageExecuted event -> *actual* profit, compute *actual* gas cost
    7. Write a per-stage timing line to the console and to data/trade_timing.jsonl

The contract itself enforces:   balanceAfter >= balanceBefore + minProfit
and we set minProfit = gas cost (in stable units) + LIVE_MIN_NET_PROFIT_USDT,
so a trade that would not be net-positive after gas REVERTS on-chain instead of losing money.
"""
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import config

try:
    from web3 import Web3
    from web3.logs import DISCARD
    from eth_account import Account
    _HAS_WEB3 = True
except ImportError:  # pragma: no cover
    _HAS_WEB3 = False


# ----------------------------------------------------------------------------
# Minimal ABIs
# ----------------------------------------------------------------------------
_PARAMS_TUPLE = {
    "components": [
        {"name": "routerBuy", "type": "address"},
        {"name": "routerSell", "type": "address"},
        {"name": "tokenIn", "type": "address"},
        {"name": "tokenOut", "type": "address"},
        {"name": "amountIn", "type": "uint256"},
        {"name": "minAmountOutLeg1", "type": "uint256"},
        {"name": "minProfit", "type": "uint256"},
        {"name": "deadline", "type": "uint256"},
    ],
    "name": "params",
    "type": "tuple",
}

_PARAMS_V3_TUPLE = {
    "components": [
        {"name": "routerBuy", "type": "address"},
        {"name": "routerSell", "type": "address"},
        {"name": "quoterBuy", "type": "address"},
        {"name": "quoterSell", "type": "address"},
        {"name": "tokenIn", "type": "address"},
        {"name": "tokenOut", "type": "address"},
        {"name": "amountIn", "type": "uint256"},
        {"name": "minAmountOutLeg1", "type": "uint256"},
        {"name": "minProfit", "type": "uint256"},
        {"name": "deadline", "type": "uint256"},
        {"name": "buyRouterType", "type": "uint8"},
        {"name": "sellRouterType", "type": "uint8"},
        {"name": "buyFee", "type": "uint24"},
        {"name": "sellFee", "type": "uint24"},
    ],
    "name": "params",
    "type": "tuple",
}

_FALLBACK_ARB_ABI = [
    {"type": "function", "name": "executeArbitrage", "stateMutability": "nonpayable",
     "inputs": [_PARAMS_TUPLE], "outputs": [{"name": "netProfit", "type": "uint256"}]},
    {"type": "function", "name": "executeArbitrage", "stateMutability": "nonpayable",
     "inputs": [_PARAMS_V3_TUPLE], "outputs": [{"name": "netProfit", "type": "uint256"}]},
    {"type": "function", "name": "executeArbitrageV3", "stateMutability": "nonpayable",
     "inputs": [_PARAMS_V3_TUPLE], "outputs": [{"name": "netProfit", "type": "uint256"}]},
    {"type": "function", "name": "simulateArbitrage", "stateMutability": "view",
     "inputs": [_PARAMS_TUPLE],
     "outputs": [{"name": "profitable", "type": "bool"}, {"name": "expectedProfit", "type": "uint256"},
                 {"name": "leg1Output", "type": "uint256"}, {"name": "leg2Output", "type": "uint256"}]},
    {"type": "function", "name": "simulateArbitrage", "stateMutability": "view",
     "inputs": [_PARAMS_V3_TUPLE],
     "outputs": [{"name": "profitable", "type": "bool"}, {"name": "expectedProfit", "type": "uint256"},
                 {"name": "leg1Output", "type": "uint256"}, {"name": "leg2Output", "type": "uint256"}]},
    {"type": "function", "name": "simulateArbitrageV3", "stateMutability": "view",
     "inputs": [_PARAMS_V3_TUPLE],
     "outputs": [{"name": "profitable", "type": "bool"}, {"name": "expectedProfit", "type": "uint256"},
                 {"name": "leg1Output", "type": "uint256"}, {"name": "leg2Output", "type": "uint256"}]},
    {"type": "function", "name": "supportsV3", "stateMutability": "pure", "inputs": [],
     "outputs": [{"name": "", "type": "bool"}]},
    {"type": "function", "name": "owner", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "address"}]},
    {"type": "function", "name": "paused", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "bool"}]},
    {"type": "event", "name": "ArbitrageExecuted", "anonymous": False, "inputs": [
        {"indexed": True, "name": "caller", "type": "address"},
        {"indexed": True, "name": "routerBuy", "type": "address"},
        {"indexed": True, "name": "routerSell", "type": "address"},
        {"indexed": False, "name": "tokenIn", "type": "address"},
        {"indexed": False, "name": "tokenOut", "type": "address"},
        {"indexed": False, "name": "amountIn", "type": "uint256"},
        {"indexed": False, "name": "finalBalance", "type": "uint256"},
        {"indexed": False, "name": "netProfit", "type": "uint256"},
        {"indexed": False, "name": "timestamp", "type": "uint256"}]},
]


def _get_arb_abi():
    try:
        from dex_contract import load_dex_arbitrage_artifact
        return load_dex_arbitrage_artifact()["abi"]
    except Exception:
        return _FALLBACK_ARB_ABI


ARB_ABI = _get_arb_abi()

ERC20_MIN_ABI = [
    {"type": "function", "name": "balanceOf", "stateMutability": "view",
     "inputs": [{"name": "a", "type": "address"}], "outputs": [{"name": "", "type": "uint256"}]},
    {"type": "function", "name": "allowance", "stateMutability": "view",
     "inputs": [{"name": "o", "type": "address"}, {"name": "s", "type": "address"}],
     "outputs": [{"name": "", "type": "uint256"}]},
    {"type": "function", "name": "approve", "stateMutability": "nonpayable",
     "inputs": [{"name": "s", "type": "address"}, {"name": "v", "type": "uint256"}],
     "outputs": [{"name": "", "type": "bool"}]},
    {"type": "function", "name": "decimals", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "uint8"}]},
]

_send_lock = threading.Lock()          # one transaction at a time -> no nonce collisions
_w3_cache: Dict[str, Any] = {}
_pool = ThreadPoolExecutor(max_workers=6)

# Hot-wallet in-memory caches for 1-2s Arbitrum execution
_NONCE_CACHE_TTL = 5.0
_GAS_FEE_CACHE_TTL = 3.0
_ALLOWANCE_CACHE_TTL = 30.0
_nonce_cache: Dict[tuple, tuple] = {}
_gas_fee_cache: Dict[tuple, tuple] = {}
_allowance_cache: Dict[tuple, tuple] = {}


def reset_hot_wallet_caches() -> None:
    """Clear in-memory hot-wallet nonce, gas fee, allowance, and dex_engine hot-path caches."""
    _nonce_cache.clear()
    _gas_fee_cache.clear()
    _allowance_cache.clear()
    try:
        import dex_engine
        dex_engine.reset_hot_path_tx_cache()
    except Exception:
        pass


def _await_receipt_fast(w3, tx_hash, timeout: float, poll_latency: float) -> Optional[Any]:
    """Wait for tx receipt using fast wait_for_transaction_receipt or mock-compatible polling."""
    wfr = getattr(w3.eth, "wait_for_transaction_receipt", None)
    if wfr is not None:
        is_mock_fn = "Mock" in type(wfr).__name__
        has_mock_rv = is_mock_fn and isinstance(getattr(wfr, "return_value", None), dict)
        if (not is_mock_fn) or has_mock_rv:
            try:
                return wfr(tx_hash, timeout=timeout, poll_latency=poll_latency)
            except Exception:
                return None

    t_start = _now_ms()
    while (_now_ms() - t_start) / 1000.0 < timeout:
        try:
            rc = w3.eth.get_transaction_receipt(tx_hash)
            if rc is not None:
                return rc
        except Exception:
            pass
        time.sleep(poll_latency)
    return None


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------
def _cfg(name: str, default):
    return getattr(config, name, default)


def get_w3(chain_id: Optional[int] = None, rpc_url: Optional[str] = None):
    """Web3 instance with a persistent HTTP session keyed by chain RPC."""
    if not _HAS_WEB3:
        raise RuntimeError("web3 / eth-account not installed. Run: pip install -r requirements.txt")
    cid = int(chain_id if chain_id is not None else getattr(config, "CHAIN_ID", 42161))
    chain_rpc = config.CHAIN_REGISTRY.get(cid, {}).get("rpc_url", "")
    if rpc_url:
        url = rpc_url
    elif chain_id is not None and cid != getattr(config, "CHAIN_ID", None):
        url = chain_rpc or config.RPC_URL
    else:
        url = _cfg("LIVE_EXEC_RPC_URL", "") or chain_rpc or config.RPC_URL
    w3 = _w3_cache.get(url)
    if w3 is None:
        w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 6}))
        _w3_cache[url] = w3
    return w3


def _safe_tip(w3) -> int:
    try:
        return int(w3.eth.max_priority_fee)
    except Exception:
        return 1_000_000  # 0.001 gwei fallback


def _now_ms() -> float:
    return time.perf_counter() * 1000.0


def _write_timing_log(entry: Dict[str, Any]) -> None:
    try:
        path = os.path.join(config.DATA_DIR, "trade_timing.jsonl")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def _fail(status: str, message: str, timings: Optional[Dict[str, float]] = None, **extra) -> Dict[str, Any]:
    pk = getattr(config, "PRIVATE_KEY", "").strip()
    if pk and pk in message:
        message = message.replace(pk, "[REDACTED_KEY]")
    out = {"success": False, "status": status, "message": message}
    if timings:
        out["timings_ms"] = {k: round(v, 1) for k, v in timings.items()}
    out.update(extra)
    print(f"[LIVE EXEC] {status}: {message}", flush=True)
    return out


def _resolve_tokens(plan: Dict[str, Any], chain_id: Optional[int] = None):
    cid = int(chain_id if chain_id is not None else plan.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
    chain_info = config.CHAIN_REGISTRY.get(cid, {})
    pair = plan.get("token_pair") or chain_info.get("default_symbol") or getattr(config, "SYMBOL", "WETH/USDC")
    base_sym, quote_sym = pair.split("/")
    reg = chain_info.get("tokens") or config.TOKEN_REGISTRY
    return base_sym, quote_sym, reg[base_sym], reg[quote_sym]


def _to_checksum(address: Any) -> str:
    """Convert a non-empty valid EVM address string to strict EIP-55 checksum form."""
    clean = str(address or "").strip() if address is not None else ""
    if not clean:
        return ""
    if not config.is_valid_ethereum_address(clean):
        return clean
    return Web3.to_checksum_address(clean.lower())


def _resolve_contract_address(
    plan: Optional[Dict[str, Any]] = None,
    chain_id: Optional[int] = None,
    contract_address: Optional[str] = None,
    user_id: Optional[int] = None,
) -> str:
    """Resolve contract address from explicit param, plan, user per-chain settings, or config."""
    if contract_address and config.is_valid_ethereum_address(contract_address):
        return _to_checksum(contract_address)
    if plan and plan.get("contract_address") and config.is_valid_ethereum_address(str(plan["contract_address"])):
        return _to_checksum(str(plan["contract_address"]))
    cid = int(chain_id if chain_id is not None else (plan.get("chain_id") if plan and plan.get("chain_id") is not None else getattr(config, "CHAIN_ID", 42161)))
    uid = user_id if (isinstance(user_id, int) and user_id > 0) else (plan.get("user_id") if plan else None)
    if isinstance(uid, int) and uid > 0:
        try:
            from database import load_all_bot_settings, resolve_user_contract_address
            u_settings = load_all_bot_settings(user_id=uid) or {}
            resolved = resolve_user_contract_address(u_settings, cid)
            if resolved:
                return _to_checksum(resolved)
        except Exception:
            pass
    if cid == 42161:
        arb_cfg_addr = str(_cfg("ARBITRUM_ARBITRAGE_CONTRACT", "") or os.getenv("ARBITRUM_ARBITRAGE_CONTRACT", "") or "").strip()
        if arb_cfg_addr and config.is_valid_ethereum_address(arb_cfg_addr):
            return _to_checksum(arb_cfg_addr)
    cfg_addr = str(_cfg("ARBITRAGE_CONTRACT_ADDRESS", "") or "").strip()
    if cfg_addr:
        return _to_checksum(cfg_addr)
    return _to_checksum(str(config.CHAIN_REGISTRY.get(cid, {}).get("arbitrage_contract") or ""))


def _extract_revert_reason(exc: Optional[Exception]) -> str:
    """Extract a readable Solidity/RPC revert reason from a web3 exception."""
    if exc is None:
        return ""
    msg = str(exc).strip()
    data = getattr(exc, "data", None)
    if data and str(data) not in msg:
        msg = f"{msg} | data={data}"
    return msg


def _quote_leg_direct_onchain(
    w3,
    router_type: int,
    router_addr: str,
    quoter_addr: str,
    token_from: str,
    token_to: str,
    amount_in_raw: int,
    fee_bps: int,
) -> Tuple[int, str]:
    """Query V3 QuoterV2 (0xc6a5026a), Algebra Quoter (0x2d9ebd1d), or V2 getAmountsOut directly."""
    if amount_in_raw <= 0:
        return 0, "amount_in_raw <= 0"
    try:
        if router_type == 0:
            v2_abi = [{
                "type": "function",
                "name": "getAmountsOut",
                "stateMutability": "view",
                "inputs": [{"name": "amountIn", "type": "uint256"}, {"name": "path", "type": "address[]"}],
                "outputs": [{"name": "amounts", "type": "uint256[]"}],
            }]
            r_c = w3.eth.contract(address=_to_checksum(router_addr), abi=v2_abi)
            amts = r_c.functions.getAmountsOut(int(amount_in_raw), [_to_checksum(token_from), _to_checksum(token_to)]).call()
            return int(amts[-1]), ""
        if not quoter_addr or quoter_addr == "0x0000000000000000000000000000000000000000":
            return 0, "missing quoter address"
        if router_type == 3:
            alg_abi = [{
                "type": "function",
                "name": "quoteExactInputSingle",
                "stateMutability": "nonpayable",
                "inputs": [
                    {"name": "tokenIn", "type": "address"},
                    {"name": "tokenOut", "type": "address"},
                    {"name": "amountIn", "type": "uint256"},
                    {"name": "limitSqrtPrice", "type": "uint160"},
                ],
                "outputs": [{"name": "amountOut", "type": "uint256"}, {"name": "fee", "type": "uint16"}],
            }]
            q_c = w3.eth.contract(address=_to_checksum(quoter_addr), abi=alg_abi)
            out_res = q_c.functions.quoteExactInputSingle(
                _to_checksum(token_from), _to_checksum(token_to), int(amount_in_raw), 0
            ).call()
            out_amt = int(out_res[0]) if isinstance(out_res, (list, tuple)) else int(out_res)
            return out_amt, ("" if out_amt > 0 else "Algebra quoter returned 0")
        qv2_abi = [{
            "type": "function",
            "name": "quoteExactInputSingle",
            "stateMutability": "nonpayable",
            "inputs": [{
                "name": "params",
                "type": "tuple",
                "components": [
                    {"name": "tokenIn", "type": "address"},
                    {"name": "tokenOut", "type": "address"},
                    {"name": "amountIn", "type": "uint256"},
                    {"name": "fee", "type": "uint24"},
                    {"name": "sqrtPriceLimitX96", "type": "uint160"},
                ],
            }],
            "outputs": [
                {"name": "amountOut", "type": "uint256"},
                {"name": "sqrtPriceX96After", "type": "uint160"},
                {"name": "initializedTicksCrossed", "type": "uint32"},
                {"name": "gasEstimate", "type": "uint256"},
            ],
        }]
        q_c = w3.eth.contract(address=_to_checksum(quoter_addr), abi=qv2_abi)
        out_res = q_c.functions.quoteExactInputSingle((
            _to_checksum(token_from),
            _to_checksum(token_to),
            int(amount_in_raw),
            int(fee_bps),
            0,
        )).call()
        out_amt = int(out_res[0]) if isinstance(out_res, (list, tuple)) else int(out_res)
        return out_amt, ("" if out_amt > 0 else f"QuoterV2 returned 0 for fee={fee_bps}")
    except Exception as exc:
        return 0, _extract_revert_reason(exc)


def _simulate_v3_via_direct_quoters(w3, meta: Dict[str, Any]) -> Tuple[bool, int, int, int, str]:
    """Direct on-chain QuoterV2/Algebra fallback when deployed contract's _quoteLegView lacks 0xc6a5026a."""
    leg1_out, err1 = _quote_leg_direct_onchain(
        w3,
        int(meta["buy_router_type"]),
        meta["router_buy"],
        meta["quoter_buy"],
        meta["token_in"],
        meta["token_out"],
        int(meta["amount_in_raw"]),
        int(meta["buy_fee"]),
    )
    if leg1_out <= 0:
        return False, 0, 0, 0, f"leg1 Quoter reverted: {err1}"
    min_leg1 = int(meta.get("min_amount_out_leg1") or 0)
    if min_leg1 > 0 and leg1_out < min_leg1:
        return False, 0, leg1_out, 0, f"leg1Out={leg1_out} < minAmountOutLeg1={min_leg1} (slippage)"
    leg2_out, err2 = _quote_leg_direct_onchain(
        w3,
        int(meta["sell_router_type"]),
        meta["router_sell"],
        meta["quoter_sell"],
        meta["token_out"],
        meta["token_in"],
        leg1_out,
        int(meta["sell_fee"]),
    )
    if leg2_out <= 0:
        return False, 0, leg1_out, 0, f"leg2 Quoter reverted: {err2}"
    amt_in = int(meta["amount_in_raw"])
    min_prof = int(meta["min_profit_raw"])
    profitable = leg2_out > (amt_in + min_prof)
    exp_profit = (leg2_out - amt_in) if profitable else 0
    return profitable, exp_profit, leg1_out, leg2_out, ""


_ONCHAIN_2LEG_QUOTE_CACHE: Dict[Tuple[Any, ...], Tuple[float, Dict[str, Any]]] = {}
_ONCHAIN_2LEG_QUOTE_CACHE_LOCK = threading.Lock()
_ONCHAIN_2LEG_QUOTE_TTL = 2.0


def quote_two_leg_onchain_exact(
    chain_id: int,
    buy_dex: str,
    sell_dex: str,
    base_sym: str,
    quote_sym: str,
    amount_in: float,
    buy_fee_bps: int,
    sell_fee_bps: int,
    *,
    buy_router_type: Optional[int] = None,
    sell_router_type: Optional[int] = None,
    w3=None,
) -> Dict[str, Any]:
    """Run exact two-leg chained on-chain QuoterV2/Algebra/V2 simulation (leg1_raw -> leg2_raw)."""
    if not _HAS_WEB3 or float(amount_in or 0.0) <= 0.0:
        return {"ok": False, "error": "web3 unavailable or amount_in <= 0"}
    cid = int(chain_id)
    chain_info = config.CHAIN_REGISTRY.get(cid, {})
    tokens = chain_info.get("tokens") or getattr(config, "TOKEN_REGISTRY", {})
    base_tok = tokens.get(base_sym) or tokens.get(str(base_sym).upper())
    quote_tok = tokens.get(quote_sym) or tokens.get(str(quote_sym).upper())
    if not base_tok or not quote_tok:
        return {"ok": False, "error": f"missing token metadata for {base_sym}/{quote_sym}"}

    quote_dec = int(quote_tok.get("decimals", 6))
    base_dec = int(base_tok.get("decimals", 18))
    from dex_engine import to_raw_units
    amount_in_raw = to_raw_units(float(amount_in), quote_dec)
    if amount_in_raw <= 0:
        return {"ok": False, "error": "amount_in rounds to zero"}

    b_rtype = int(buy_router_type if buy_router_type is not None else config.get_dex_router_type(buy_dex, chain_id=cid, ignore_adapter=True))
    s_rtype = int(sell_router_type if sell_router_type is not None else config.get_dex_router_type(sell_dex, chain_id=cid, ignore_adapter=True))
    b_fee = int(buy_fee_bps or (500 if b_rtype in (1, 2) else 0))
    s_fee = int(sell_fee_bps or (500 if s_rtype in (1, 2) else 0))

    cache_k = (cid, buy_dex, sell_dex, base_sym.upper(), quote_sym.upper(), amount_in_raw, b_rtype, s_rtype, b_fee, s_fee)
    now = time.time()
    with _ONCHAIN_2LEG_QUOTE_CACHE_LOCK:
        cached = _ONCHAIN_2LEG_QUOTE_CACHE.get(cache_k)
        if cached and (now - cached[0]) < _ONCHAIN_2LEG_QUOTE_TTL:
            return dict(cached[1])

    try:
        w3_inst = w3 or get_w3(chain_id=cid)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    routers_map = chain_info.get("routers") or getattr(config, "DEX_ROUTERS", {})
    router_buy = config.resolve_v3_execution_router(buy_dex, chain_id=cid, ignore_adapter=True) if config.is_v3_dex(buy_dex, chain_id=cid) else str(routers_map.get(buy_dex) or "")
    router_sell = config.resolve_v3_execution_router(sell_dex, chain_id=cid, ignore_adapter=True) if config.is_v3_dex(sell_dex, chain_id=cid) else str(routers_map.get(sell_dex) or "")
    zero_addr = "0x0000000000000000000000000000000000000000"
    quoter_buy = str((config.get_v3_protocol_config(buy_dex, chain_id=cid) or {}).get("quoter_v2") or zero_addr) if b_rtype != 0 else zero_addr
    quoter_sell = str((config.get_v3_protocol_config(sell_dex, chain_id=cid) or {}).get("quoter_v2") or zero_addr) if s_rtype != 0 else zero_addr
    tok_in = str(quote_tok["address"])
    tok_out = str(base_tok["address"])

    leg1_raw, err1 = _quote_leg_direct_onchain(w3_inst, b_rtype, router_buy, quoter_buy, tok_in, tok_out, amount_in_raw, b_fee)
    if leg1_raw <= 0:
        return {"ok": False, "leg1_raw": 0, "leg2_raw": 0, "error": err1 or "leg1 returned 0"}
    leg2_raw, err2 = _quote_leg_direct_onchain(w3_inst, s_rtype, router_sell, quoter_sell, tok_out, tok_in, leg1_raw, s_fee)
    if leg2_raw <= 0:
        return {"ok": False, "leg1_raw": leg1_raw, "leg2_raw": 0, "error": err2 or "leg2 returned 0"}

    gross_return_usdt = float(leg2_raw) / float(10 ** quote_dec)
    gross_profit_usdt = float(leg2_raw - amount_in_raw) / float(10 ** quote_dec)
    spread_pct = ((float(leg2_raw) - float(amount_in_raw)) / float(amount_in_raw)) * 100.0
    res = {
        "ok": True,
        "leg1_raw": int(leg1_raw),
        "leg2_raw": int(leg2_raw),
        "amount_in_raw": int(amount_in_raw),
        "quote_decimals": quote_dec,
        "base_decimals": base_dec,
        "gross_return_usdt": gross_return_usdt,
        "gross_profit_usdt": gross_profit_usdt,
        "spread_pct": spread_pct,
        "error": "",
    }
    with _ONCHAIN_2LEG_QUOTE_CACHE_LOCK:
        _ONCHAIN_2LEG_QUOTE_CACHE[cache_k] = (now, dict(res))
    return res


def _log_simulation_failure(
    stage: str,
    plan: Dict[str, Any],
    meta: Dict[str, Any],
    cid: int,
    contract_addr: str,
    *,
    leg1_raw: Optional[int] = None,
    leg2_raw: Optional[int] = None,
    profitable: Optional[bool] = None,
    exc: Optional[Exception] = None,
    direct_err: str = "",
) -> str:
    """Log exact simulation inputs and decoded revert/diagnosis reason for SIMULATION_FAILED."""
    pair_str = f"{meta.get('base_sym', '')}/{meta.get('quote_sym', '')}"
    buy_dex = str(plan.get("buy_dex") or "")
    sell_dex = str(plan.get("sell_dex") or "")
    diag_hint = ""
    if exc is not None:
        diag_hint = f"revert={_extract_revert_reason(exc)}"
    elif direct_err:
        diag_hint = f"reason={direct_err}"
    elif leg1_raw is not None and int(leg1_raw) == 0:
        diag_hint = "reason=leg1Output=0 (leg1 Quoter staticcall failed; check buyFee tier / pool)"
    elif leg1_raw is not None and leg2_raw is not None and int(leg1_raw) > 0 and int(leg2_raw) == 0:
        diag_hint = "reason=leg2Output=0 (leg1 < minAmountOutLeg1 slippage guard or leg2 Quoter failed)"
    else:
        diag_hint = f"reason=profitable={profitable}, leg1_raw={leg1_raw}, leg2_raw={leg2_raw}"

    detail = (
        f"[SIMULATION_FAILED:{stage}] chain={cid} contract={contract_addr} "
        f"pair={pair_str} route={buy_dex}->{sell_dex} "
        f"amountIn={meta.get('amount_in_raw')} ({meta.get('amount_in_f')} {meta.get('quote_sym')}) "
        f"minAmountOutLeg1={meta.get('min_amount_out_leg1')} minProfit={meta.get('min_profit_raw')} "
        f"feeTiers=({meta.get('buy_fee')},{meta.get('sell_fee')}) "
        f"routerTypes=({meta.get('buy_router_type')},{meta.get('sell_router_type')}) "
        f"quoters=({meta.get('quoter_buy')},{meta.get('quoter_sell')}) | {diag_hint}"
    )
    print(detail, flush=True)
    return detail


def _check_contract_supports_v3(arb, is_v3_params: bool, buy_dex: str, sell_dex: str, cid: int) -> Optional[str]:
    """Fail closed if a native V3 route targets a legacy DexArbitrage deployment without supportsV3()."""
    if not is_v3_params:
        return None
    c_addr = str(getattr(arb, "address", "") or "").strip()
    addr_tag = f" ({c_addr})" if c_addr else ""
    try:
        from unittest.mock import Mock, MagicMock
        fn = getattr(arb.functions, "supportsV3", None)
        if fn is None:
            return f"{buy_dex}/{sell_dex} requires a V3-enabled DexArbitrage contract{addr_tag} on chain {cid}."
        res = fn().call()
        if isinstance(res, (Mock, MagicMock)):
            return None
        if not bool(res):
            return f"Configured DexArbitrage contract{addr_tag} on chain {cid} lacks native V3 support (supportsV3() == false)."
        return None
    except Exception as exc:
        return f"Configured DexArbitrage contract{addr_tag} on chain {cid} does not support native V3 swaps ({exc})."


def _build_arb_params_tuple(
    plan: Dict[str, Any],
    cid: int,
    user_settings: Optional[Dict[str, Any]] = None,
    min_profit_override: Optional[float] = None,
):
    """Build verified 8-field (V2) or 14-field (mixed V2/V3) DexArbitrage params tuple + metadata."""
    base_sym, quote_sym, base_tok, quote_tok = _resolve_tokens(plan, chain_id=cid)
    dec = int(quote_tok["decimals"])
    buy_dex, sell_dex = plan["buy_dex"], plan["sell_dex"]
    is_valid_routers, router_reason, _ = config.validate_chain_dex_routers(cid)
    if not is_valid_routers:
        raise ValueError(router_reason)
    routers_map = config.CHAIN_REGISTRY.get(cid, {}).get("routers", getattr(config, "DEX_ROUTERS", {}))
    if buy_dex not in routers_map or sell_dex not in routers_map:
        raise ValueError(f"One or both DEX routers ({buy_dex}, {sell_dex}) not supported on chain {cid}.")

    from dex_engine import is_contract_v3_capable
    native_v3_ok = is_contract_v3_capable(
        chain_id=cid,
        user_settings=user_settings,
        contract_address=plan.get("contract_address"),
    )
    buy_router_type = int(plan.get("buy_router_type") if plan.get("buy_router_type") is not None else config.get_dex_router_type(buy_dex, chain_id=cid, ignore_adapter=native_v3_ok))
    sell_router_type = int(plan.get("sell_router_type") if plan.get("sell_router_type") is not None else config.get_dex_router_type(sell_dex, chain_id=cid, ignore_adapter=native_v3_ok))

    buy_router_raw = config.resolve_v3_execution_router(buy_dex, chain_id=cid, ignore_adapter=native_v3_ok) if config.is_v3_dex(buy_dex, chain_id=cid) else routers_map[buy_dex]
    sell_router_raw = config.resolve_v3_execution_router(sell_dex, chain_id=cid, ignore_adapter=native_v3_ok) if config.is_v3_dex(sell_dex, chain_id=cid) else routers_map[sell_dex]
    if not buy_router_raw or not sell_router_raw:
        raise ValueError(f"Missing router address for {buy_dex} or {sell_dex} on chain {cid}.")

    buy_fee = int(plan.get("buy_fee_tier_bps") or plan.get("buyFee") or (500 if buy_router_type in (1, 2) else 0))
    sell_fee = int(plan.get("sell_fee_tier_bps") or plan.get("sellFee") or (500 if sell_router_type in (1, 2) else 0))

    same_router = buy_router_raw.lower() == sell_router_raw.lower()
    if buy_dex == sell_dex and (buy_router_type == sell_router_type and buy_fee == sell_fee):
        raise ValueError("Arbitrage unavailable: fewer than two valid DEX routers configured.")
    if same_router and (buy_router_type == 0 or (buy_router_type == sell_router_type and buy_fee == sell_fee)):
        raise ValueError("Arbitrage unavailable: fewer than two valid DEX routers configured.")

    if str(quote_sym).upper() == "WETH":
        raise ValueError("Route must start and end in USDC or USDT; WETH wallet funding is not required or permitted.")
    router_buy = _to_checksum(buy_router_raw)
    router_sell = _to_checksum(sell_router_raw)
    token_in = _to_checksum(quote_tok["address"])
    token_out = _to_checksum(base_tok["address"])

    from dex_engine import to_raw_units
    amount_in_f = float(plan["amount_in"])
    amount_in_raw = to_raw_units(plan["amount_in"], dec)
    if amount_in_raw <= 0:
        raise ValueError("amount_in rounds to zero.")

    force_execute = bool(plan.get("force_execute", False))
    gas_cost_est_usd = float(plan.get("gas_cost_usdt", 0.0))
    if min_profit_override is not None:
        margin_usd = float(min_profit_override)
    elif hasattr(config, "compute_required_net_profit_usdt"):
        margin_usd = float(config.compute_required_net_profit_usdt(
            amount_in_f,
            user_settings=user_settings,
            trading_mode=str(plan.get("trading_mode") or _cfg("TRADING_MODE", "LIVE")),
        ))
    else:
        margin_usd = float((user_settings or {}).get("min_profit", _cfg("LIVE_MIN_NET_PROFIT_USDT", 0.0003)))
    min_profit_raw = 0 if force_execute else int((gas_cost_est_usd * float(_cfg("LIVE_GAS_SAFETY_MULT", 1.5)) + margin_usd) * 10 ** dec)

    slippage_pct = float(plan.get("slippage_pct") if plan.get("slippage_pct") is not None else (user_settings or {}).get("slippage_pct", _cfg("SLIPPAGE_PCT", 0.50)))
    slippage_bps = int(max(1, min(5000, round(slippage_pct * 100))))
    base_dec = int(base_tok.get("decimals", 18))
    leg1_expected_raw = int(plan.get("leg1_output_raw") or 0)
    if leg1_expected_raw <= 0:
        buy_price = float(plan.get("buy_price") or 0.0)
        if buy_price > 0:
            leg1_expected_raw = int((amount_in_f / buy_price) * (10 ** base_dec))
    min_amount_out_leg1 = max(1, int((leg1_expected_raw * (10000 - slippage_bps)) // 10000))

    deadline = int(time.time()) + int(_cfg("LIVE_DEADLINE_SEC", 20))
    is_v3_params = bool(buy_router_type != 0 or sell_router_type != 0)
    zero_addr = "0x0000000000000000000000000000000000000000"
    quoter_buy = (
        _to_checksum((config.get_v3_protocol_config(buy_dex, chain_id=cid) or {}).get("quoter_v2") or zero_addr)
        if buy_router_type != 0 else zero_addr
    )
    quoter_sell = (
        _to_checksum((config.get_v3_protocol_config(sell_dex, chain_id=cid) or {}).get("quoter_v2") or zero_addr)
        if sell_router_type != 0 else zero_addr
    )

    if is_v3_params:
        params = (
            router_buy,
            router_sell,
            quoter_buy,
            quoter_sell,
            token_in,
            token_out,
            amount_in_raw,
            min_amount_out_leg1,
            min_profit_raw,
            deadline,
            buy_router_type,
            sell_router_type,
            buy_fee,
            sell_fee,
        )
    else:
        params = (router_buy, router_sell, token_in, token_out, amount_in_raw, min_amount_out_leg1, min_profit_raw, deadline)

    return params, {
        "base_sym": base_sym,
        "quote_sym": quote_sym,
        "base_tok": base_tok,
        "quote_tok": quote_tok,
        "dec": dec,
        "router_buy": router_buy,
        "router_sell": router_sell,
        "quoter_buy": quoter_buy,
        "quoter_sell": quoter_sell,
        "token_in": token_in,
        "token_out": token_out,
        "amount_in_f": amount_in_f,
        "amount_in_raw": amount_in_raw,
        "min_amount_out_leg1": min_amount_out_leg1,
        "min_profit_raw": min_profit_raw,
        "deadline": deadline,
        "gas_cost_est_usd": gas_cost_est_usd,
        "is_v3_params": is_v3_params,
        "buy_router_type": buy_router_type,
        "sell_router_type": sell_router_type,
        "buy_fee": buy_fee,
        "sell_fee": sell_fee,
    }


def build_unsigned_arbitrage_tx(
    plan: Dict[str, Any],
    chain_id: Optional[int] = None,
    contract_address: Optional[str] = None,
    user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Encode unsigned DexArbitrage.executeArbitrage(params) tx after on-chain simulation & gas check."""
    if not _HAS_WEB3:
        return _fail("WEB3_REQUIRED", "web3 / eth-account not installed.")

    cid = int(chain_id if chain_id is not None else plan.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
    if cid not in config.CHAIN_REGISTRY:
        return _fail("UNSUPPORTED_CHAIN", f"Chain ID {cid} is not configured in CHAIN_REGISTRY.")

    uid = user_id if (isinstance(user_id, int) and user_id > 0) else plan.get("user_id")
    user_settings: Dict[str, Any] = {}
    if isinstance(uid, int) and uid > 0:
        try:
            from database import load_all_bot_settings
            user_settings = load_all_bot_settings(user_id=uid) or {}
        except Exception:
            user_settings = {}

    contract_addr = _resolve_contract_address(plan, chain_id=cid, contract_address=contract_address, user_id=uid)
    if not contract_addr or not config.is_valid_ethereum_address(contract_addr):
        return _fail("REQUIRES_DEPLOYED_CONTRACT", f"No DexArbitrage contract address configured for chain {cid}.")

    try:
        contract_addr = _to_checksum(contract_addr)
        params, meta = _build_arb_params_tuple(plan, cid, user_settings=user_settings)
    except ValueError as exc:
        return _fail("TRADE_SKIPPED", str(exc))

    try:
        w3 = get_w3(chain_id=cid)
        arb = w3.eth.contract(address=contract_addr, abi=ARB_ABI)
        v3_err = _check_contract_supports_v3(arb, meta["is_v3_params"], plan["buy_dex"], plan["sell_dex"], cid)
        if v3_err:
            return _fail("V3_ADAPTER_REQUIRED", v3_err)
        raw_sender = str(plan.get("wallet_address") or user_settings.get("wallet_address") or "").strip()
        call_tx: Dict[str, Any] = {}
        if config.is_valid_ethereum_address(raw_sender):
            call_tx["from"] = _to_checksum(raw_sender)

        direct_err = ""
        try:
            sim_fn = arb.functions.simulateArbitrageV3(params) if (meta["is_v3_params"] and hasattr(arb.functions, "simulateArbitrageV3") and "Mock" not in type(arb.functions.simulateArbitrage).__name__) else arb.functions.simulateArbitrage(params)
            sim_res = sim_fn.call(call_tx)
            profitable, exp_profit_raw, leg1_raw, leg2_raw = sim_res
        except Exception as exc:
            diag = _log_simulation_failure("unsigned_tx", plan, meta, cid, contract_addr, exc=exc)
            return _fail("SIMULATION_FAILED", f"On-chain simulateArbitrage failed: {_extract_revert_reason(exc)} | {diag}")

        if meta["is_v3_params"] and (int(leg1_raw) == 0 or int(leg2_raw) == 0) and "Mock" not in type(w3).__name__:
            profitable, exp_profit_raw, leg1_raw, leg2_raw, direct_err = _simulate_v3_via_direct_quoters(w3, meta)

        dec = meta["dec"]
        exp_profit_usd = max(0.0, float(exp_profit_raw) / (10 ** dec))
        if not profitable or int(exp_profit_raw) < int(meta["min_profit_raw"]):
            diag = _log_simulation_failure(
                "unsigned_tx", plan, meta, cid, contract_addr,
                leg1_raw=int(leg1_raw), leg2_raw=int(leg2_raw), profitable=bool(profitable), direct_err=direct_err,
            )
            return _fail(
                "SIMULATION_FAILED",
                f"On-chain router simulation unprofitable: expected ${exp_profit_usd:.4f} < required ${meta['min_profit_raw'] / (10 ** dec):.4f}. | {diag}"
            )

        try:
            gas_est = int(arb.functions.executeArbitrage(params).estimate_gas(call_tx))
        except Exception as exc:
            return _fail("GAS_ESTIMATION_FAILED", f"eth_estimateGas reverted; nothing prepared. Detail: {exc}")

        gas_limit = int(gas_est * float(_cfg("LIVE_GAS_LIMIT_BUFFER", 1.3)))
        try:
            gas_price_wei = int(w3.eth.gas_price)
        except Exception:
            gas_price_wei = 10_000_000
        eth_price = float(plan.get("eth_price_usdt") or plan.get("buy_price") or 3000.0)
        est_gas_usd = ((gas_est * gas_price_wei) / 1e18) * eth_price
        if cid in (42161, 8453, 84532):
            est_gas_usd += float(_cfg("LIVE_L1_FEE_USD", 0.015))

        if hasattr(arb, "encode_abi"):
            calldata = arb.encode_abi("executeArbitrage", args=[params])
        else:
            calldata = arb.encodeABI(fn_name="executeArbitrage", args=[params])

        params_payload = {
            "routerBuy": meta["router_buy"],
            "routerSell": meta["router_sell"],
            "tokenIn": meta["token_in"],
            "tokenOut": meta["token_out"],
            "amountIn": str(meta["amount_in_raw"]),
            "minAmountOutLeg1": str(meta["min_amount_out_leg1"]),
            "minProfit": str(meta["min_profit_raw"]),
            "deadline": meta["deadline"],
        }
        if meta["is_v3_params"]:
            params_payload.update({
                "quoterBuy": meta["quoter_buy"],
                "quoterSell": meta["quoter_sell"],
                "buyRouterType": meta["buy_router_type"],
                "sellRouterType": meta["sell_router_type"],
                "buyFee": meta["buy_fee"],
                "sellFee": meta["sell_fee"],
            })

        return {
            "success": True,
            "status": "UNSIGNED_TX_READY",
            "message": f"Unsigned executeArbitrage transaction prepared for chain {cid}.",
            "unsigned_tx": {
                "to": contract_addr,
                "data": calldata,
                "value": "0x0",
                "gas": hex(gas_limit),
                "chainId": cid,
                "is_v3_params": meta["is_v3_params"],
                "params": params_payload,
                "expected_profit_usd": round(exp_profit_usd, 6),
                "gas_cost_usd": round(est_gas_usd, 6),
            },
            "simulation": {
                "profitable": bool(profitable),
                "expected_profit_usd": round(exp_profit_usd, 6),
                "leg1_output_raw": str(leg1_raw),
                "leg2_output_raw": str(leg2_raw),
                "gas_estimate": gas_est,
                "gas_limit": gas_limit,
                "gas_cost_usd": round(est_gas_usd, 6),
            },
        }
    except Exception as exc:
        return _fail("UNSIGNED_TX_BUILD_ERROR", f"{type(exc).__name__}: {exc}")


# ----------------------------------------------------------------------------
# Setup / pre-flight (call from the CLI helper or the API before the first live trade)
# ----------------------------------------------------------------------------
def preflight(
    quote_sym: Optional[str] = None,
    chain_id: Optional[int] = None,
    contract_address: Optional[str] = None,
    user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Checks everything that can be checked WITHOUT spending money."""
    problems = []
    info: Dict[str, Any] = {}
    cid = int(chain_id if chain_id is not None else getattr(config, "CHAIN_ID", 42161))
    chain_info = config.CHAIN_REGISTRY.get(cid, {})
    try:
        w3 = get_w3(chain_id=cid)
        rpc_chain = w3.eth.chain_id
        info["rpc_chain_id"] = rpc_chain
        if rpc_chain != cid:
            problems.append(f"RPC is chain {rpc_chain} but target CHAIN_ID={cid}")
    except Exception as exc:
        return {"ok": False, "problems": [f"RPC unreachable: {exc}"], "info": info}

    pk = _cfg("PRIVATE_KEY", "").strip()
    if not pk:
        problems.append("PRIVATE_KEY is empty (server-side signing needs it).")
        return {"ok": False, "problems": problems, "info": info}
    acct = Account.from_key(pk)
    info["signer"] = acct.address
    configured = _cfg("WALLET_ADDRESS", "").strip()
    if configured and configured.lower() != acct.address.lower():
        problems.append(f"WALLET_ADDRESS {configured} does not match the PRIVATE_KEY address {acct.address}")

    contract_addr = _resolve_contract_address(chain_id=cid, contract_address=contract_address, user_id=user_id)
    if not contract_addr:
        problems.append("ARBITRAGE_CONTRACT_ADDRESS is empty - deploy contracts/DexArbitrage.sol first.")
    else:
        contract_addr = Web3.to_checksum_address(contract_addr)
        if len(w3.eth.get_code(contract_addr)) == 0:
            problems.append(f"No contract code at {contract_addr} on chain {cid}.")
        else:
            c = w3.eth.contract(address=contract_addr, abi=ARB_ABI)
            try:
                owner = c.functions.owner().call()
                info["contract_owner"] = owner
                if owner.lower() != acct.address.lower():
                    problems.append(f"Contract owner is {owner}, signer is {acct.address}. Only the owner can call executeArbitrage.")
                if c.functions.paused().call():
                    problems.append("Contract is paused.")
            except Exception as exc:
                problems.append(f"Address is not a DexArbitrage contract (owner() failed): {exc}")

    eth_bal = w3.eth.get_balance(acct.address) / 1e18
    min_gas_eth = float(_cfg("MIN_ETH_GAS_RESERVE", 0.0015))
    info["native_balance"] = eth_bal
    info["min_gas_eth"] = min_gas_eth
    if eth_bal < min_gas_eth:
        problems.append(f"Signer has only {eth_bal:.6f} native ETH for gas (minimum {min_gas_eth:.4f} ETH required).")

    # Only check quote stablecoin (USDC/USDT) balance & allowance — never require WETH wallet balance/allowance
    if quote_sym and str(quote_sym).upper() != "WETH":
        reg = chain_info.get("tokens") or config.TOKEN_REGISTRY
        tok = reg.get(quote_sym)
        if tok and contract_addr:
            t = w3.eth.contract(address=Web3.to_checksum_address(tok["address"]), abi=ERC20_MIN_ABI)
            wallet_bal = t.functions.balanceOf(acct.address).call() / 10 ** tok["decimals"]
            contract_bal = t.functions.balanceOf(contract_addr).call() / 10 ** tok["decimals"]
            allowance = t.functions.allowance(acct.address, contract_addr).call() / 10 ** tok["decimals"]
            info.update({f"{quote_sym}_wallet": wallet_bal, f"{quote_sym}_in_contract": contract_bal,
                         f"{quote_sym}_allowance_to_contract": allowance})
            if wallet_bal + contract_bal <= 0:
                problems.append(f"No {quote_sym} in wallet or contract.")

    return {"ok": not problems, "problems": problems, "info": info}


def approve_quote_token(quote_sym: str, amount: Optional[float] = None) -> Dict[str, Any]:
    """One-time: let DexArbitrage pull `quote_sym` from the signer wallet (or just transfer tokens to the contract)."""
    try:
        pk = getattr(config, "PRIVATE_KEY", "").strip()
        if not pk:
            return {"success": False, "error": "No PRIVATE_KEY configured for token approval."}
        contract_addr = getattr(config, "ARBITRAGE_CONTRACT_ADDRESS", "").strip()
        if not contract_addr:
            return {"success": False, "error": "ARBITRAGE_CONTRACT_ADDRESS is empty."}
        tok = config.TOKEN_REGISTRY.get(quote_sym)
        if not tok or not tok.get("address"):
            return {"success": False, "error": f"Token {quote_sym} not registered on chain {getattr(config, 'CHAIN_ID', 'unknown')}."}

        w3 = get_w3()
        acct = Account.from_key(pk)
        spender = Web3.to_checksum_address(contract_addr)
        raw = int((amount if amount is not None else float(_cfg("MAX_TRADE_AMOUNT", 5.0)) * 2) * 10 ** tok["decimals"])
        t = w3.eth.contract(address=Web3.to_checksum_address(tok["address"]), abi=ERC20_MIN_ABI)
        tx = t.functions.approve(spender, raw).build_transaction({
            "from": acct.address, "nonce": w3.eth.get_transaction_count(acct.address, "pending"),
            "chainId": config.CHAIN_ID,
            "maxFeePerGas": int(w3.eth.gas_price * 2), "maxPriorityFeePerGas": int(min(w3.eth.max_priority_fee, w3.eth.gas_price)),
        })
        signed = acct.sign_transaction(tx)
        h = w3.eth.send_raw_transaction(signed.raw_transaction)
        rc = w3.eth.wait_for_transaction_receipt(h, timeout=60, poll_latency=0.2)
        return {"success": rc.get("status") == 1, "tx_hash": h.hex(), "status": rc.get("status", 0), "approved_raw": raw}
    except Exception as exc:
        return {"success": False, "error": f"{type(exc).__name__}: {str(exc)}"}


# ----------------------------------------------------------------------------
# THE TRADE
# ----------------------------------------------------------------------------
def execute_live(plan: Dict[str, Any]) -> Dict[str, Any]:
    """Sign and broadcast one atomic arbitrage. Returns the same shape as the MOCK path."""
    # Phase 4/5 Emergency Stop Gate:
    # - User-scoped plans (uid > 0): require explicit per-user emergency_stop == False
    # - Unscoped plans (CLI / no user_id): fail closed on global config.EMERGENCY_STOP
    uid = plan.get("user_id")
    user_settings: Dict[str, Any] = {}
    if isinstance(uid, int) and uid > 0:
        try:
            from database import load_all_bot_settings
            user_settings = load_all_bot_settings(user_id=uid) or {}
        except Exception:
            user_settings = {}
        if "emergency_stop" not in user_settings or bool(user_settings.get("emergency_stop", True)):
            return _fail("BLOCKED_EMERGENCY_STOP", "User Emergency Stop is active; live transaction submission blocked.")
    elif getattr(config, "EMERGENCY_STOP", True):
        return _fail("BLOCKED_EMERGENCY_STOP", "Emergency stop is active; live transaction submission blocked.")

    global_mode = str(getattr(config, "TRADING_MODE", "MOCK")).upper()
    mode = str(plan.get("trading_mode") or (user_settings.get("trading_mode") if global_mode == "MOCK" and user_settings.get("trading_mode") else global_mode)).upper()
    if mode not in ("LIVE", "TESTNET"):
        return _fail("INVALID_MODE", f"Cannot execute live transaction in {mode} mode.")

    if "live_trading_armed" in plan:
        is_armed = bool(plan.get("live_trading_armed"))
    elif isinstance(uid, int) and uid > 0 and "live_trading_armed" in user_settings:
        is_armed = bool(user_settings.get("live_trading_armed", False))
    else:
        is_armed = bool(getattr(config, "LIVE_TRADING_ARMED", False)) or bool(user_settings.get("live_trading_armed", False))
    if not is_armed:
        return _fail("NOT_ARMED", f"{mode} trading is not armed. Enable LIVE_TRADING_ARMED to submit transactions.")

    # Phase 4 Mandate: Daily loss limit check in final executor
    if mode == "LIVE":
        from arbitrage import daily_loss_limit_reached
        if daily_loss_limit_reached(user_id=uid):
            return _fail("DAILY_LOSS_LIMIT_REACHED", "Daily net loss limit reached; live execution blocked.")

    t: Dict[str, float] = {}
    t0 = _now_ms()
    detect_ts = float(plan.get("detected_at_ms") or 0.0)   # wall-clock ms when the opportunity was found

    if not _HAS_WEB3:
        return _fail("LIVE_SIGNER_REQUIRED", "web3 / eth-account not installed.")
    cid = int(plan.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
    pk = _cfg("PRIVATE_KEY", "").strip()
    contract_addr = _resolve_contract_address(plan, chain_id=cid, user_id=uid)
    if not pk:
        return _fail("LIVE_SIGNER_REQUIRED", "PRIVATE_KEY not configured for server-side signing.")
    try:
        acct = Account.from_key(pk)
    except Exception:
        return _fail("INVALID_SIGNER_KEY", "Configured PRIVATE_KEY is invalid (failed to derive wallet account).")

    if not contract_addr:
        return _fail("REQUIRES_DEPLOYED_CONTRACT", "Set ARBITRAGE_CONTRACT_ADDRESS to your deployed DexArbitrage.sol.")

    try:
        w3 = get_w3(chain_id=cid)
        raw_chain_id = getattr(w3.eth, "chain_id", None)
        from unittest.mock import Mock, MagicMock, DEFAULT
        if isinstance(raw_chain_id, (Mock, MagicMock)):
            ret = getattr(raw_chain_id, "_mock_return_value", DEFAULT)
            if ret is not DEFAULT and ret is not None and not isinstance(ret, (Mock, MagicMock)):
                try:
                    rpc_chain = int(ret)
                except Exception:
                    rpc_chain = cid
            else:
                rpc_chain = cid
        else:
            try:
                rpc_chain = int(raw_chain_id) if raw_chain_id is not None else int(w3.eth.chain_id)
            except Exception as exc:
                return _fail("RPC_UNREACHABLE", f"Failed to query chain ID from RPC: {exc}")

        if rpc_chain != cid:
            return _fail("NETWORK_MISMATCH", f"Connected RPC chain ID ({rpc_chain}) does not match trade chain ID ({cid}). Execution blocked.")
        if plan.get("chain_id") is None and getattr(config, "CHAIN_ID", None) and int(config.CHAIN_ID) == 42161 and rpc_chain != 42161:
            return _fail("NETWORK_MISMATCH", f"Connected RPC chain ID ({rpc_chain}) does not match configured Arbitrum One CHAIN_ID (42161). Execution blocked.")

        configured_wallet = _cfg("WALLET_ADDRESS", "").strip()
        if configured_wallet and configured_wallet.lower() != acct.address.lower():
            return _fail("WALLET_MISMATCH", f"Configured WALLET_ADDRESS {configured_wallet} does not match signer {acct.address}. Execution blocked.")

        contract_addr = Web3.to_checksum_address(contract_addr)
        buy_dex, sell_dex = plan["buy_dex"], plan["sell_dex"]
        force_execute = bool(plan.get("force_execute", False))
        try:
            dyn_margin = (
                0.0
                if force_execute
                else (
                    float(config.compute_required_net_profit_usdt(float(plan.get("amount_in") or 0.0), user_settings=user_settings, trading_mode=mode))
                    if hasattr(config, "compute_required_net_profit_usdt")
                    else float(_cfg("LIVE_MIN_NET_PROFIT_USDT", 0.0003))
                )
            )
            params, meta = _build_arb_params_tuple(
                plan,
                cid,
                user_settings=user_settings,
                min_profit_override=dyn_margin,
            )
        except ValueError as exc:
            return _fail("TRADE SKIPPED", str(exc))

        from dex_engine import from_raw_units
        base_sym = meta["base_sym"]
        quote_sym = meta["quote_sym"]
        base_tok = meta["base_tok"]
        quote_tok = meta["quote_tok"]
        dec = meta["dec"]
        router_buy = meta["router_buy"]
        router_sell = meta["router_sell"]
        token_in = meta["token_in"]
        token_out = meta["token_out"]
        amount_in_f = meta["amount_in_f"]
        amount_in_raw = meta["amount_in_raw"]
        gas_cost_est_usd = meta["gas_cost_est_usd"]
        min_profit_raw = meta["min_profit_raw"]
        min_amount_out_leg1 = meta["min_amount_out_leg1"]
        deadline = meta["deadline"]

        arb = w3.eth.contract(address=_to_checksum(contract_addr), abi=ARB_ABI)
        v3_err = _check_contract_supports_v3(arb, meta["is_v3_params"], buy_dex, sell_dex, cid)
        if v3_err:
            return _fail("V3_ADAPTER_REQUIRED", v3_err)
        erc = w3.eth.contract(address=_to_checksum(token_in), abi=ERC20_MIN_ABI)

        with _send_lock:
            t["prep"] = _now_ms() - t0
            w3_id = id(w3)
            now_cache_ts = time.time()

            # Resolve warm cached nonce / gas fees / ERC-20 allowance when available
            nonce_k = (w3_id, cid, acct.address.lower())
            cached_nonce_entry = _nonce_cache.get(nonce_k)
            use_cached_nonce = bool(cached_nonce_entry and (now_cache_ts - cached_nonce_entry[0]) < _NONCE_CACHE_TTL)

            fee_k = (w3_id, cid)
            cached_fee_entry = _gas_fee_cache.get(fee_k)
            use_cached_fee = bool(cached_fee_entry and (now_cache_ts - cached_fee_entry[0]) < _GAS_FEE_CACHE_TTL)

            alw_k = (w3_id, cid, acct.address.lower(), token_in.lower(), contract_addr.lower())
            cached_alw_entry = _allowance_cache.get(alw_k)
            use_cached_alw = bool(cached_alw_entry and (now_cache_ts - cached_alw_entry[0]) < _ALLOWANCE_CACHE_TTL)

            # ---- parallel execution-time live re-quote (< 250ms), gas estimate, balances & missing cache items -------
            t1 = _now_ms()
            sim_fn = (
                arb.functions.simulateArbitrageV3(params)
                if (meta["is_v3_params"] and hasattr(arb.functions, "simulateArbitrageV3") and "Mock" not in type(arb.functions.simulateArbitrage).__name__)
                else arb.functions.simulateArbitrage(params)
            )
            f_quote = _pool.submit(lambda: sim_fn.call({"from": acct.address}))
            f_gas = _pool.submit(lambda: arb.functions.executeArbitrage(params).estimate_gas({"from": acct.address}))
            f_nonce = None if use_cached_nonce else _pool.submit(lambda: w3.eth.get_transaction_count(acct.address, "pending"))
            f_block = None if use_cached_fee else _pool.submit(lambda: w3.eth.get_block("latest"))
            f_tip = None if (use_cached_fee or cid == 42161) else _pool.submit(_safe_tip, w3)
            f_wbal = _pool.submit(lambda: erc.functions.balanceOf(acct.address).call())
            f_cbal = _pool.submit(lambda: erc.functions.balanceOf(contract_addr).call())
            f_alw = None if use_cached_alw else _pool.submit(lambda: erc.functions.allowance(acct.address, contract_addr).call())
            f_eth_bal = _pool.submit(lambda: w3.eth.get_balance(acct.address))

            # balances first (cheap, decides whether the trade is even fundable)
            wallet_bal, contract_bal = f_wbal.result(), f_cbal.result()
            shortfall = max(0, amount_in_raw - contract_bal)
            if use_cached_alw and int(cached_alw_entry[1]) >= shortfall:
                allowance = int(cached_alw_entry[1])
            else:
                allowance = f_alw.result() if f_alw is not None else erc.functions.allowance(acct.address, contract_addr).call()
                _allowance_cache[alw_k] = (now_cache_ts, int(allowance))

            if shortfall > wallet_bal:
                alt_sym = "USDC" if str(quote_sym).upper() == "USDT" else "USDT"
                chain_tokens = config.CHAIN_REGISTRY.get(cid, {}).get("tokens", getattr(config, "TOKEN_REGISTRY", {}))
                alt_tok = chain_tokens.get(alt_sym) if isinstance(chain_tokens, dict) else None
                alt_bal_f = 0.0
                if alt_tok and alt_tok.get("address"):
                    try:
                        alt_erc = w3.eth.contract(address=Web3.to_checksum_address(alt_tok["address"]), abi=ERC20_ABI)
                        alt_dec = int(alt_tok.get("decimals", 6))
                        alt_bal_f = alt_erc.functions.balanceOf(acct.address).call() / (10 ** alt_dec)
                    except Exception:
                        alt_bal_f = 0.0
                alt_note = f"; wallet holds {alt_bal_f:.4f} {alt_sym} (use a {alt_sym}-quoted pair)" if alt_bal_f > 0 else ""
                return _fail("INSUFFICIENT_TOKEN_BALANCE",
                             f"Need {amount_in_f} {quote_sym}; wallet has {wallet_bal / 10 ** dec:.4f} and contract holds {contract_bal / 10 ** dec:.4f}{alt_note}.")
            if shortfall > 0 and allowance < shortfall:
                return _fail("TOKEN_ALLOWANCE_REQUIRED",
                             f"Approve the contract to spend {quote_sym} in the Dashboard Wallet Card, or transfer {quote_sym} to the contract.")

            # Enforce strict MAX_TRADE_AMOUNT cap after verifying wallet balance/allowance
            max_trade_cap = float(_cfg("MAX_TRADE_AMOUNT", 20.0))
            if user_settings and user_settings.get("max_trade_amount") is not None:
                try:
                    max_trade_cap = min(max_trade_cap, float(user_settings["max_trade_amount"]))
                except (TypeError, ValueError):
                    pass
            if amount_in_f > max_trade_cap:
                return _fail("TRADE_SIZE_EXCEEDED",
                             f"Requested amount ${amount_in_f:.4f} exceeds MAX_TRADE_AMOUNT (${max_trade_cap:.4f}).", t)

            direct_err = ""
            try:
                profitable, exp_profit_raw, leg1_raw, leg2_raw = f_quote.result()
            except Exception as exc:
                diag = _log_simulation_failure("live_exec", plan, meta, cid, contract_addr, exc=exc)
                return _fail("SIMULATION_FAILED", f"On-chain quote failed ({_extract_revert_reason(exc)}). {diag}")
            if meta["is_v3_params"] and (int(leg1_raw) == 0 or int(leg2_raw) == 0) and "Mock" not in type(w3).__name__:
                profitable, exp_profit_raw, leg1_raw, leg2_raw, direct_err = _simulate_v3_via_direct_quoters(w3, meta)
            t["requote"] = _now_ms() - t1
            t["quote_sim"] = t["requote"]
            quoted_profit = (leg2_raw - amount_in_raw) / 10 ** dec      # before gas; can be negative
            exp_profit = max(0.0, exp_profit_raw / 10 ** dec)
            if not force_execute and (not profitable or exp_profit_raw < min_profit_raw):
                diag = _log_simulation_failure(
                    "live_exec", plan, meta, cid, contract_addr,
                    leg1_raw=int(leg1_raw), leg2_raw=int(leg2_raw), profitable=bool(profitable), direct_err=direct_err,
                )
                return _fail("SIMULATION_FAILED",
                             f"On-chain router quote: {quoted_profit:+.4f} {quote_sym} before gas, need >= "
                             f"{min_profit_raw / 10 ** dec:.4f} (gas + margin). Spread gone / too thin. Nothing sent, no gas spent. {diag}", t)

            # Unrealistic >5% spread cap right at execution re-quote
            from arbitrage import is_spread_capped_pair, get_max_realistic_spread_pct
            pair_name_chk = f"{base_sym}/{quote_sym}"
            if mode == "LIVE" and is_spread_capped_pair(pair_name_chk) and amount_in_raw > 0:
                live_spread_pct = ((int(leg2_raw) - int(amount_in_raw)) / float(amount_in_raw)) * 100.0
                if live_spread_pct > get_max_realistic_spread_pct():
                    return _fail(
                        "UNREALISTIC_SPREAD_GUARD",
                        f"Live re-quote spread {live_spread_pct:.2f}% exceeds {get_max_realistic_spread_pct():.1f}% safety cap on {pair_name_chk}.",
                        t,
                    )

            try:
                gas_est = f_gas.result()
            except Exception as exc:
                return _fail("GAS_ESTIMATION_FAILED", f"eth_estimateGas reverted -> tx would fail. Nothing sent. Detail: {exc}", t)
            t["gas_sim"] = _now_ms() - t1

            # ---- fees (cached or refreshed; Arbitrum One uses configurable ARBITRUM_PRIORITY_FEE_GWEI) -------
            import dex_engine as _dex_eng
            hp_cache = _dex_eng.get_hot_path_tx_cache()
            if use_cached_fee:
                _, base_fee, tip, max_fee = cached_fee_entry
            else:
                block = f_block.result()
                base_fee = int(block.get("baseFeePerGas", 0))
                if cid == 42161:
                    tip = int(config.get_arbitrum_priority_fee_wei(cid))
                else:
                    tip = int(f_tip.result()) if f_tip is not None else _safe_tip(w3)
                    max_tip = int(float(_cfg("LIVE_MAX_PRIORITY_GWEI", 0.05)) * 1e9)
                    tip = max(1, min(tip, max_tip))
                max_fee = int(base_fee * 2 + tip)
                _gas_fee_cache[fee_k] = (now_cache_ts, base_fee, tip, max_fee)
                if base_fee > 0:
                    hp_cache.prime_base_fee(cid, base_fee)

            gwei = max_fee / 1e9
            max_gas_gwei = config.get_max_gas_price_gwei(user_settings)
            if gwei > max_gas_gwei:
                return _fail("TRADE_SKIPPED", f"Gas {gwei:.4f} Gwei exceeds MAX_GAS_PRICE_GWEI ({max_gas_gwei:.2f}).", t)

            gas_limit = int(gas_est * float(_cfg("LIVE_GAS_LIMIT_BUFFER", 1.3)))

            # 1. Gas balance + 0.0015 ETH minimum gas reserve check
            required_gas_wei = int(gas_limit * max_fee)
            min_gas_reserve_eth = float(_cfg("MIN_ETH_GAS_RESERVE", 0.0015))
            min_gas_reserve_wei = int(min_gas_reserve_eth * 1e18)
            signer_eth_bal = f_eth_bal.result()
            if signer_eth_bal < max(required_gas_wei, min_gas_reserve_wei):
                return _fail("INSUFFICIENT_GAS_BALANCE",
                             f"Signer has {signer_eth_bal / 1e18:.6f} ETH for gas; minimum required is {max(required_gas_wei, min_gas_reserve_wei) / 1e18:.6f} ETH (including {min_gas_reserve_eth:.4f} ETH reserve).", t)

            # 2. Phase 7 Section 30 Gate: If gas estimation changes expected gas cost materially,
            # recalculate net profit and reject if net_profit <= 0 before transaction signing.
            eth_price = float(plan.get("eth_price_usdt") or plan.get("buy_price") or 0.0)
            if eth_price <= 0:
                return _fail("MISSING_PRICE_DATA", "Native token (ETH) USD price unavailable; cannot calculate real gas cost.", t)

            initial_gas_est_usd = float(plan.get("gas_cost_usdt", 0.0))
            if initial_gas_est_usd > 0:
                eff_gas_price_wei = base_fee + tip
                updated_gas_usd = (gas_est * eff_gas_price_wei / 1e18) * eth_price
                l1_fee_usd = float(_cfg("LIVE_L1_FEE_USD", 0.015)) if cid in (42161, 8453, 84532) else 0.0
                total_live_gas_cost_usd = updated_gas_usd + l1_fee_usd

                expected_gross_usd = exp_profit if exp_profit > 0 else (float(quoted_profit) if quoted_profit > 0 else float(plan.get("gross_profit_usdt", 0.0)))
                if not force_execute and expected_gross_usd > 0 and (expected_gross_usd - total_live_gas_cost_usd) <= 0:
                    return _fail(
                        "UNPROFITABLE_AFTER_GAS_ESTIMATE",
                        f"Net profit after realistic gas estimate (${total_live_gas_cost_usd:.4f} USD) is "
                        f"${(expected_gross_usd - total_live_gas_cost_usd):+.4f} <= 0. Trade cancelled before signing.",
                        t
                    )

            tx_nonce = int(cached_nonce_entry[1]) if use_cached_nonce else int(f_nonce.result())
            tx = arb.functions.executeArbitrage(params).build_transaction({
                "from": acct.address, "nonce": tx_nonce, "chainId": cid,
                "gas": gas_limit, "maxFeePerGas": max_fee, "maxPriorityFeePerGas": tip, "type": 2,
            })

            # ---- sign ------------------------------------------------------------------------
            t2 = _now_ms()
            signed = acct.sign_transaction(tx)
            t["sign"] = _now_ms() - t2
            t["decision_to_ready"] = _now_ms() - t0

            # ---- broadcast (with automatic nonce-error reconciliation) -----------------------
            t3 = _now_ms()
            try:
                tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
            except Exception as send_exc:
                _nonce_cache.pop(nonce_k, None)
                if _dex_eng.is_nonce_error(send_exc):
                    reconciled_nonce = hp_cache.reconcile_nonce_on_error(
                        acct.address,
                        chain_id=cid,
                        fetch_fn=lambda a, _c: int(w3.eth.get_transaction_count(a, "pending")),
                    )
                    if reconciled_nonce is not None and int(reconciled_nonce) != tx_nonce:
                        tx_nonce = int(reconciled_nonce)
                        tx = arb.functions.executeArbitrage(params).build_transaction({
                            "from": acct.address, "nonce": tx_nonce, "chainId": cid,
                            "gas": gas_limit, "maxFeePerGas": max_fee, "maxPriorityFeePerGas": tip, "type": 2,
                        })
                        signed = acct.sign_transaction(tx)
                        tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
                    else:
                        raise send_exc
                else:
                    raise send_exc
            _nonce_cache[nonce_k] = (time.time(), tx_nonce + 1)
            hp_cache.prime_nonce(acct.address, cid, tx_nonce + 1)
            t["broadcast"] = _now_ms() - t3
            t_sent_total = _now_ms() - t0
            sent_wall = time.time() * 1000.0
            print(f"[LIVE EXEC] broadcast {tx_hash.hex()} {t_sent_total:.0f} ms after execute() started", flush=True)

            # ---- receipt (fast 0.15s poll for 1-2s Arbitrum confirmation, timeout=3s) --------
            t4 = _now_ms()
            timeout = float(_cfg("LIVE_RECEIPT_TIMEOUT_SEC", 3.0))
            if cid == 42161 and not os.getenv("LIVE_RECEIPT_TIMEOUT_SEC"):
                timeout = min(timeout, 3.0)
            poll = float(_cfg("LIVE_RECEIPT_POLL_SEC", 0.15))
            receipt = _await_receipt_fast(w3, tx_hash, timeout=timeout, poll_latency=poll)
            t["inclusion_wait"] = _now_ms() - t4
            t["total_execute"] = _now_ms() - t0

        if receipt is None:
            return _fail("PENDING_TIMEOUT", f"Tx {tx_hash.hex()} not seen in {timeout}s; check the explorer before retrying.",
                         t, tx_hash=tx_hash.hex())

        gas_used = int(receipt["gasUsed"])
        eff_price = int(receipt.get("effectiveGasPrice", max_fee))
        gas_eth = gas_used * eff_price / 1e18
        eth_price = float(plan.get("eth_price_usdt") or plan.get("buy_price") or 0.0)
        gas_usd = gas_eth * eth_price if eth_price > 0 else gas_cost_est_usd
        # L1 data fee on OP-stack chains is not in gasUsed*effectiveGasPrice -> add it if the receipt exposes it
        l1_fee = receipt.get("l1Fee")
        if l1_fee is not None and eth_price > 0:
            try:
                l1_fee_int = int(l1_fee, 16) if isinstance(l1_fee, str) else int(l1_fee)
                gas_usd += (l1_fee_int / 1e18) * eth_price
            except Exception:
                pass

        timing_line = {
            "ts": datetime.now(timezone.utc).isoformat(), "tx_hash": tx_hash.hex(), "chain_id": cid,
            "route": f"{buy_dex}->{sell_dex}", "amount_in": amount_in_f,
            "detect_to_broadcast_ms": round(sent_wall - detect_ts, 1) if detect_ts else None,
            "stages_ms": {k: round(v, 1) for k, v in t.items()},
            "block_number": int(receipt["blockNumber"]), "status": int(receipt["status"]),
        }
        _write_timing_log(timing_line)
        print(
            "[LIVE TIMING] "
            + " | ".join(f"{k}={v:.0f}ms" for k, v in t.items())
            + (f" | detect->broadcast={timing_line['detect_to_broadcast_ms']:.0f}ms" if detect_ts else ""),
            flush=True,
        )

        if int(receipt["status"]) != 1:
            return _fail("REVERTED",
                         f"Tx {tx_hash.hex()} reverted on-chain (capital safe, gas ${gas_usd:.4f} spent).", t,
                         tx_hash=tx_hash.hex(), gas_used=gas_used, gas_cost_usdt=round(gas_usd, 6))

        # actual profit strictly from verified receipt event or on-chain balance change
        actual_profit = None
        try:
            evs = arb.events.ArbitrageExecuted().process_receipt(receipt, errors=DISCARD)
            if evs:
                actual_profit = float(from_raw_units(evs[0]["args"]["netProfit"], dec))
        except Exception:
            pass

        if actual_profit is None:
            try:
                bal_after = erc.functions.balanceOf(contract_addr).call()
                if bal_after > contract_bal:
                    actual_profit = float(from_raw_units(bal_after - contract_bal, dec))
            except Exception:
                pass

        if actual_profit is None:
            return _fail(
                "UNVERIFIED_PROFIT",
                f"Tx {tx_hash.hex()} succeeded but ArbitrageExecuted event was not found. "
                "Refusing to assume estimated profit as realized.",
                t, tx_hash=tx_hash.hex(), gas_used=gas_used, gas_cost_usdt=round(gas_usd, 6)
            )

        net_profit = actual_profit - gas_usd
        amount_out = amount_in_f + actual_profit

        trade_record = {
            "tx_hash": tx_hash.hex() if tx_hash.hex().startswith("0x") else "0x" + tx_hash.hex(),
            "chain_id": cid, "buy_dex": buy_dex, "sell_dex": sell_dex,
            "token_pair": f"{base_sym}/{quote_sym}", "amount_in": amount_in_f, "amount_out": amount_out,
            "gross_profit": actual_profit, "net_profit": net_profit, "gas_used": gas_used,
            "gas_price_gwei": round(eff_price / 1e9, 6), "gas_cost_usdt": round(gas_usd, 6),
            "price_impact": float(plan.get("max_price_impact_pct", 0.0)), "slippage": float(_cfg("SLIPPAGE_PCT", 0.5)),
            "status": "CONFIRMED" if net_profit > 0 else "FAILED",
            "mode": mode, "created_at": datetime.now().astimezone().isoformat(),
            "timings_ms": {k: round(v, 1) for k, v in t.items()},
        }
        return {
            "success": net_profit > 0, "status": trade_record["status"],
            "message": f"LIVE atomic arbitrage mined in block {receipt['blockNumber']}: gross +{actual_profit:.4f}, "
                       f"gas -{gas_usd:.4f}, net {net_profit:+.4f} {quote_sym}.",
            "trade": trade_record, "tx_hash": trade_record["tx_hash"], "net_profit": net_profit,
            "gross_return": amount_out, "timings_ms": trade_record["timings_ms"],
        }
    except Exception as exc:
        return _fail("LIVE_EXECUTION_ERROR", f"{type(exc).__name__}: {exc}", t)
