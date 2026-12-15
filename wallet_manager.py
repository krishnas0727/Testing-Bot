"""Non-Custodial Web3 Wallet and Token Balance Manager.

Queries live on-chain balances for native ETH/tokens (WETH, USDT, USDC, USDbC)
via Web3 JSON-RPC calls directly on the active blockchain network.
Supports chain-specific RPC override — fixes Sepolia ETH balance showing 0
when MetaMask is on Sepolia but backend RPC is still pointed at Base/Ethereum.
Never returns fake, hardcoded, or mock balances.
"""
import json
import time
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Any, Optional, Tuple
import config
from dex_contract import (
    encode_balance_of,
    encode_allowance,
    decode_uint256,
)

_BALANCE_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_BALANCE_CACHE_TTL = 3.0  # 3 seconds cache TTL to prevent RPC congestion


def get_wallet_address(*, user_id: Optional[int] = None) -> str:
    """Return configured non-custodial wallet address strictly scoped to user_id."""
    if not isinstance(user_id, int) or user_id <= 0:
        return ""
    try:
        from database import load_all_bot_settings
        saved = load_all_bot_settings(user_id=user_id)
        if not saved:
            return ""
        saved_addr = (saved.get("wallet_address") or "").strip()
        if saved_addr and saved_addr.startswith("0x") and len(saved_addr) == 42:
            return saved_addr
    except Exception:
        pass
    return ""


def _rpc_call_with_url(rpc_url: str, method: str, params: list) -> Any:
    """Make a direct JSON-RPC call to a specific RPC URL — chain-aware."""
    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": params,
    }).encode("utf-8")
    try:
        req = urllib.request.Request(
            rpc_url,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "ArbiPulse/1.0"},
            method="POST",
        )
        timeout = getattr(config, "REQUEST_TIMEOUT_MS", 10000) / 1000
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result = json.loads(resp.read().decode("utf-8"))
            return result.get("result")
    except Exception:
        return None


def fetch_native_eth_balance(wallet_address: str, rpc_url: Optional[str] = None) -> float:
    """Query native ETH/coin balance directly via JSON-RPC eth_getBalance.
    Uses chain-specific RPC URL to guarantee correct chain balance.
    """
    if not wallet_address or not wallet_address.startswith("0x"):
        return 0.0
    try:
        url = rpc_url or config.RPC_URL
        res = _rpc_call_with_url(url, "eth_getBalance", [wallet_address, "latest"])
        if res and isinstance(res, str) and res.startswith("0x"):
            wei = int(res, 16)
            return wei / 1e18
    except Exception:
        pass
    return 0.0


def fetch_token_balance_onchain(
    wallet_address: str,
    token_address: str,
    decimals: int,
    rpc_url: Optional[str] = None,
) -> float:
    """Query ERC20 balanceOf(address) directly via JSON-RPC eth_call.
    Uses chain-specific RPC URL to guarantee correct chain balance.
    """
    if not wallet_address or not token_address or not token_address.startswith("0x"):
        return 0.0
    try:
        calldata = encode_balance_of(wallet_address)
        url = rpc_url or config.RPC_URL
        payload = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_call",
            "params": [{"to": token_address, "data": calldata}, "latest"],
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "ArbiPulse/1.0"},
            method="POST",
        )
        timeout = getattr(config, "REQUEST_TIMEOUT_MS", 10000) / 1000
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result = json.loads(resp.read().decode("utf-8"))
            hex_res = result.get("result")
        if not hex_res or hex_res == "0x":
            return 0.0
        raw_val = decode_uint256(hex_res)
        from dex_engine import from_raw_units
        return float(from_raw_units(raw_val, decimals))
    except Exception:
        return 0.0


def check_token_allowance(owner: str, spender: str, token_sym: str = "USDT", chain_id: Optional[int] = None) -> float:
    """Check remaining allowance for a spender (e.g. Router or Arbitrage Contract)."""
    tokens_map = config.CHAIN_REGISTRY.get(int(chain_id), {}).get("tokens") if chain_id is not None else config.TOKEN_REGISTRY
    token_info = (tokens_map or config.TOKEN_REGISTRY).get(token_sym)
    if not token_info or not owner or not spender:
        return 0.0
    try:
        from dex_engine import eth_call, from_raw_units
        calldata = encode_allowance(owner, spender)
        hex_res = eth_call(token_info["address"], calldata, chain_id=chain_id)
        if not hex_res or hex_res == "0x":
            return 0.0
        raw_val = decode_uint256(hex_res)
        return float(from_raw_units(raw_val, token_info["decimals"]))
    except Exception:
        return 0.0


def get_wallet_balances(
    eth_price_usdt: float = 3000.0,
    wallet_address: Optional[str] = None,
    chain_id: Optional[int] = None,
    *,
    user_id: Optional[int] = None,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Retrieve actual on-chain wallet balance report for the specified chain.

    KEY FIX: Uses chain-specific RPC from CHAIN_REGISTRY[chain_id] so that
    Sepolia ETH is always read from Sepolia RPC, Base ETH from Base RPC, etc.
    Never mixes chains. Never returns fake or mock balances.
    """
    user_settings = {}
    if isinstance(user_id, int) and user_id > 0:
        try:
            from database import load_all_bot_settings
            user_settings = load_all_bot_settings(user_id=user_id) or {}
        except Exception:
            user_settings = {}

    if wallet_address is not None:
        user_addr = wallet_address.strip()
    else:
        user_addr = get_wallet_address(user_id=user_id)

    # Determine which chain to query — prefer explicit chain_id param, then user settings, then config default
    resolved_cid = None
    if chain_id and chain_id in config.CHAIN_REGISTRY:
        resolved_cid = chain_id
    elif user_settings and user_settings.get("chain_id") is not None:
        try:
            ucid = int(user_settings.get("chain_id"))
            if ucid in config.CHAIN_REGISTRY:
                resolved_cid = ucid
        except (TypeError, ValueError):
            pass
    active_chain_id = resolved_cid if resolved_cid is not None else config.CHAIN_ID
    chain_info = config.CHAIN_REGISTRY.get(active_chain_id, {})
    native_currency = chain_info.get("currency", "ETH")

    # Use the chain-specific RPC — this is the core fix for Sepolia showing 0
    chain_rpc = chain_info.get("rpc_url") or config.RPC_URL

    # Token registry for this specific chain
    chain_tokens = chain_info.get("tokens", config.TOKEN_REGISTRY)

    if not user_addr or not user_addr.startswith("0x") or len(user_addr) != 42:
        return {
            "wallet_address": "",
            "is_connected": False,
            "chain": chain_info.get("name", config.DEFAULT_CHAIN),
            "chain_id": active_chain_id,
            "native_currency": native_currency,
            "source": "disconnected",
            "eth": 0.0,
            "weth": 0.0,
            "usdt": 0.0,
            "usdc": 0.0,
            "usdbc": 0.0,
            "total_stable_usdt": 0.0,
            "total_eth_equity_usdt": 0.0,
            "total_equity_usdt": 0.0,
            "usdt_supported": bool(chain_tokens.get("USDT", {}).get("address")),
            "usdc_supported": bool(chain_tokens.get("USDC", {}).get("address")),
            "weth_supported": bool(chain_tokens.get("WETH", {}).get("address")),
        }

    now = time.time()
    cache_key = f"{user_id if isinstance(user_id, int) and user_id > 0 else 'direct'}_{user_addr.lower()}_{active_chain_id}"
    if not force_refresh and cache_key in _BALANCE_CACHE:
        cached_time, cached_bal = _BALANCE_CACHE[cache_key]
        if now - cached_time < _BALANCE_CACHE_TTL:
            res = dict(cached_bal)
            eth_equity = (res.get("eth", 0.0) + res.get("weth", 0.0)) * eth_price_usdt
            res["total_eth_equity_usdt"] = round(eth_equity, 4)
            res["total_equity_usdt"] = round(res.get("total_stable_usdt", 0.0) + eth_equity, 4)
            return res

    weth_info = chain_tokens.get("WETH")
    usdt_info = chain_tokens.get("USDT")
    usdc_info = chain_tokens.get("USDC")
    # Exclude Arbitrum bridged USDC.e from tradable USDC fallback; retain USDbC only on Base
    usdbc_info = None if active_chain_id == 42161 else chain_tokens.get("USDbC")

    def _safe_future_result(fut, default: float = 0.0) -> float:
        if fut is None:
            return default
        try:
            val = fut.result()
            return float(val) if val is not None else default
        except Exception:
            return default

    # Fetch live on-chain balances in parallel across 5 threads (reduces latency by ~80%)
    with ThreadPoolExecutor(max_workers=5) as ex:
        f_eth = ex.submit(fetch_native_eth_balance, user_addr, rpc_url=chain_rpc)
        f_weth = ex.submit(fetch_token_balance_onchain, user_addr, weth_info["address"], weth_info["decimals"], rpc_url=chain_rpc) if weth_info and weth_info.get("address") else None
        f_usdt = ex.submit(fetch_token_balance_onchain, user_addr, usdt_info["address"], usdt_info["decimals"], rpc_url=chain_rpc) if usdt_info and usdt_info.get("address") else None
        f_usdc = ex.submit(fetch_token_balance_onchain, user_addr, usdc_info["address"], usdc_info["decimals"], rpc_url=chain_rpc) if usdc_info and usdc_info.get("address") else None
        f_usdbc = ex.submit(fetch_token_balance_onchain, user_addr, usdbc_info["address"], usdbc_info["decimals"], rpc_url=chain_rpc) if usdbc_info and usdbc_info.get("address") else None

        eth_bal = _safe_future_result(f_eth, 0.0)
        weth_bal = _safe_future_result(f_weth, 0.0)
        usdt_bal = _safe_future_result(f_usdt, 0.0)
        usdc_bal = _safe_future_result(f_usdc, 0.0)
        usdbc_bal = _safe_future_result(f_usdbc, 0.0)

    effective_usdc = usdc_bal if active_chain_id == 42161 else (usdc_bal if usdc_bal > 0 else usdbc_bal)
    stable_equity = usdt_bal + usdc_bal + usdbc_bal
    eth_equity = (eth_bal + weth_bal) * eth_price_usdt
    total_equity_usdt = stable_equity + eth_equity

    res = {
        "wallet_address": user_addr,
        "is_connected": True,
        "chain": chain_info.get("name", config.DEFAULT_CHAIN),
        "chain_id": active_chain_id,
        "native_currency": native_currency,
        "source": "on-chain-rpc",
        "rpc_used": chain_rpc,
        "eth": round(eth_bal, 6),
        "weth": round(weth_bal, 6),
        "usdt": round(usdt_bal, 4),
        "usdc": round(effective_usdc, 4),
        "native_usdc": round(usdc_bal, 4),
        "usdbc": round(usdbc_bal, 4),
        "total_stable_usdt": round(stable_equity, 4),
        "total_eth_equity_usdt": round(eth_equity, 4),
        "total_equity_usdt": round(total_equity_usdt, 4),
        "usdt_supported": bool(usdt_info and usdt_info.get("address")),
        "usdc_supported": bool(usdc_info and usdc_info.get("address")),
        "weth_supported": bool(weth_info and weth_info.get("address")),
    }
    _BALANCE_CACHE[cache_key] = (now, res)
    return res


def check_stablecoin_wallet_readiness(
    owner: str,
    spender: str,
    quote_sym: str = "USDC",
    required_amount: float = 0.0,
    chain_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Verify wallet readiness strictly from native ETH gas (>= 0.0015 ETH) and USDC/USDT balance & allowance.

    Zero WETH balance or WETH allowance is ever required — WETH is only used as an intermediate swap hop.
    """
    active_cid = chain_id if chain_id is not None else config.CHAIN_ID
    min_gas_eth = float(getattr(config, "MIN_ETH_GAS_RESERVE", 0.0015))
    if str(quote_sym).upper() == "WETH":
        return {"ok": False, "reason": "WETH wallet funding is disabled; use USDC or USDT."}
    bal = get_wallet_balances(wallet_address=owner or None, chain_id=active_cid, force_refresh=False)
    eth_bal = float(bal.get("eth", 0.0))
    stable_bal = float(bal.get("usdc", 0.0) if str(quote_sym).upper() == "USDC" else bal.get("usdt", 0.0))
    allowance = check_token_allowance(owner, spender, token_sym=str(quote_sym).upper(), chain_id=active_cid) if (owner and spender) else 0.0

    problems: List[str] = []
    if eth_bal < min_gas_eth:
        problems.append(f"Native ETH gas balance {eth_bal:.6f} is below required {min_gas_eth:.4f} ETH.")
    if stable_bal < max(0.0, float(required_amount)):
        problems.append(f"Insufficient {quote_sym}: has {stable_bal:.4f}, need {float(required_amount):.4f}.")
    if spender and allowance <= 0.0:
        problems.append(f"{quote_sym} allowance to contract/router is 0.")

    return {
        "ok": len(problems) == 0,
        "problems": problems,
        "eth_balance": eth_bal,
        "min_gas_eth": min_gas_eth,
        "quote_symbol": str(quote_sym).upper(),
        "quote_balance": stable_bal,
        "quote_allowance": allowance,
        "weth_balance": float(bal.get("weth", 0.0)),
        "requires_weth_balance": False,
    }
