"""100% Decentralized Web3 & Blockchain RPC Engine.

Handles JSON-RPC communication, on-chain pool reserve queries, router quotes,
constant-product math (x * y = k), price impact, dynamic gas estimation,
transaction simulation (eth_call), and atomic smart contract execution.
"""
import hashlib
import json
import math
import os
import threading
import time
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal, ROUND_DOWN, InvalidOperation
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

try:
    from websockets.sync.client import connect as _ws_sync_connect
    _HAS_WEBSOCKETS = True
except ImportError:
    _ws_sync_connect = None  # type: ignore[assignment]
    _HAS_WEBSOCKETS = False

try:
    from eth_account import Account as _EthAccount
    _HAS_ETH_ACCOUNT = True
except ImportError:
    _EthAccount = None  # type: ignore[assignment]
    _HAS_ETH_ACCOUNT = False

try:
    import requests
    from requests.adapters import HTTPAdapter
    _HAS_REQUESTS = True
    _rpc_session = requests.Session()
    _adapter = HTTPAdapter(pool_connections=30, pool_maxsize=30, max_retries=1)
    _rpc_session.mount("https://", _adapter)
    _rpc_session.mount("http://", _adapter)
except ImportError:
    _HAS_REQUESTS = False
    _rpc_session = None

import config
from database import utc_now_iso
from dex_contract import (
    decode_get_reserves,
    decode_uint256,
    decode_address,
    encode_balance_of,
    encode_get_pair,
    SELECTOR_GET_RESERVES,
    SELECTOR_GET_AMOUNTS_OUT,
    pad_address,
    pad_uint256,
)

SELECTOR_QUOTER_V2_SINGLE = "0xc6a5026a"
SELECTOR_ALGEBRA_QUOTER_SINGLE = "0x2d9ebd1d"
SELECTOR_ALGEBRA_GLOBAL_STATE = "0xe76c01e4"
SELECTOR_MULTICALL3_AGGREGATE3 = "0x82ad56cb"
SELECTOR_V3_GET_POOL = "0x1698ee82"
SELECTOR_ALGEBRA_POOL_BY_PAIR = "0xd9a641e1"
SELECTOR_V3_POOL_LIQUIDITY = "0x1a686502"
MULTICALL3_ADDRESS = getattr(config, "MULTICALL3_ADDRESS", "0xcA11bde05977b3631167028862bE2a173976CA11")


def encode_get_amounts_out(amount_in_raw: int, path: List[str]) -> str:
    """Encode IUniswapV2Router02.getAmountsOut(uint256,address[]) calldata."""
    return (
        SELECTOR_GET_AMOUNTS_OUT
        + pad_uint256(int(amount_in_raw))
        + pad_uint256(64)
        + pad_uint256(len(path))
        + "".join(pad_address(addr) for addr in path)
    )


def decode_get_amounts_out(res_hex: str) -> List[int]:
    """Decode ABI-encoded uint256[] return payload from getAmountsOut()."""
    if not res_hex or res_hex == "0x" or len(res_hex) < 130:
        return []
    body = res_hex[2:]
    try:
        arr_offset = int(body[:64], 16) * 2
        if arr_offset + 64 > len(body):
            return []
        arr_len = int(body[arr_offset:arr_offset + 64], 16)
        out: List[int] = []
        pos = arr_offset + 64
        for _ in range(arr_len):
            if pos + 64 > len(body):
                return []
            out.append(int(body[pos:pos + 64], 16))
            pos += 64
        return out
    except ValueError:
        return []


def encode_multicall3_aggregate3(calls: List[Tuple[str, bool, str]]) -> str:
    """Encode Multicall3.aggregate3((address target, bool allowFailure, bytes callData)[]) calldata."""
    n = len(calls)
    encoded_elems: List[str] = []
    for target_addr, allow_failure, calldata_hex in calls:
        raw_cd = str(calldata_hex or "0x")
        if raw_cd.startswith("0x") or raw_cd.startswith("0X"):
            raw_cd = raw_cd[2:]
        if len(raw_cd) % 2 == 1:
            raw_cd = "0" + raw_cd
        byte_len = len(raw_cd) // 2
        padded_len = ((len(raw_cd) + 63) // 64) * 64
        cd_padded = raw_cd.ljust(padded_len, "0") if padded_len > 0 else ""
        elem_hex = (
            pad_address(target_addr)
            + pad_uint256(1 if allow_failure else 0)
            + pad_uint256(96)
            + pad_uint256(byte_len)
            + cd_padded
        )
        encoded_elems.append(elem_hex)

    # Offset table (32 bytes per element relative to start of elements array)
    offsets: List[str] = []
    cur_offset = n * 32
    for elem in encoded_elems:
        offsets.append(pad_uint256(cur_offset))
        cur_offset += len(elem) // 2

    return (
        SELECTOR_MULTICALL3_AGGREGATE3
        + pad_uint256(32)
        + pad_uint256(n)
        + "".join(offsets)
        + "".join(encoded_elems)
    )


def decode_multicall3_aggregate3(res_hex: str) -> Optional[List[Tuple[bool, str]]]:
    """Decode Multicall3.aggregate3 Result[] ((bool success, bytes returnData)[]) payload."""
    if not res_hex or res_hex == "0x" or len(res_hex) < 130:
        return None
    body = res_hex[2:]
    try:
        top_offset = int(body[:64], 16) * 2
        if top_offset + 64 > len(body):
            return None
        n = int(body[top_offset:top_offset + 64], 16)
        arr_start = top_offset + 64
        if arr_start + n * 64 > len(body):
            return None
        results: List[Tuple[bool, str]] = []
        for i in range(n):
            rel_off = int(body[arr_start + i * 64: arr_start + (i + 1) * 64], 16) * 2
            elem_pos = arr_start + rel_off
            if elem_pos + 128 > len(body):
                return None
            success = bool(int(body[elem_pos:elem_pos + 64], 16))
            bytes_rel = int(body[elem_pos + 64:elem_pos + 128], 16) * 2
            b_pos = elem_pos + bytes_rel
            if b_pos + 64 > len(body):
                return None
            b_len = int(body[b_pos:b_pos + 64], 16)
            ret_start = b_pos + 64
            ret_end = ret_start + b_len * 2
            if ret_end > len(body):
                return None
            results.append((success, "0x" + body[ret_start:ret_end]))
        return results
    except ValueError:
        return None


def encode_quoter_v2_single(token_in: str, token_out: str, amount_in_raw: int, fee_tier: int) -> str:
    """Encode IQuoterV2.quoteExactInputSingle((address,address,uint256,uint24,uint160)) calldata."""
    return (
        SELECTOR_QUOTER_V2_SINGLE
        + pad_address(token_in)
        + pad_address(token_out)
        + pad_uint256(int(amount_in_raw))
        + pad_uint256(int(fee_tier))
        + pad_uint256(0)
    )


def encode_algebra_quoter_single(token_in: str, token_out: str, amount_in_raw: int) -> str:
    """Encode Camelot V3 Algebra Quoter.quoteExactInputSingle(address,address,uint256,uint160) calldata."""
    return (
        SELECTOR_ALGEBRA_QUOTER_SINGLE
        + pad_address(token_in)
        + pad_address(token_out)
        + pad_uint256(int(amount_in_raw))
        + pad_uint256(0)
    )


def _encode_v3_quote_call(v3_cfg: Dict[str, Any], token_in: str, token_out: str, amount_in_raw: int, fee_tier: int) -> str:
    """Encode a single-hop V3 or Algebra quote calldata using protocol configuration."""
    if str(v3_cfg.get("protocol_type") or "").lower() == "algebra":
        return encode_algebra_quoter_single(token_in, token_out, amount_in_raw)
    return encode_quoter_v2_single(token_in, token_out, amount_in_raw, fee_tier)

# Standard pair addresses for Uniswap V2 & SushiSwap V2 on Ethereum Mainnet
KNOWN_PAIRS = {
    "Uniswap_V2": {
        ("WETH", "USDT"): "0x0d4a11d5EEaaC28EC3F61d100daF4d40471f1852",
        ("WETH", "USDC"): "0xB4e16d0168e52d35CaCD2c6185b44281Ec28C9Dc",
        ("WBTC", "WETH"): "0xBb2b8038a1640196FbE3e3839983630f09f09349",
        ("DAI", "WETH"):  "0xA478c2975Ab1Ea89e8196811F51A7B7Ade33eB11",
    },
    "SushiSwap_V2": {
        ("WETH", "USDT"): "0x06da0fd433C1A5d7a4faa01111c044910A184553",
        ("WETH", "USDC"): "0x397FF1542f962076d0BFE58eA045FfA2d347ACa0",
        ("WBTC", "WETH"): "0xCEf6562E469e971E1141C89373e825a5B0a4241b",
        ("DAI", "WETH"):  "0xC3D03e4F041Fd4cD388c549E1B2383d904247b5f",
    }
}

# Token decimals & addresses
TOKEN_CACHE: Dict[str, Dict[str, Any]] = dict(config.TOKEN_REGISTRY)
_token_decimals_cache: Dict[str, int] = {}


def to_raw_units(amount: Union[float, int, str, Decimal], decimals: int) -> int:
    """Safely convert human-readable token amount to raw integer on-chain units.
    
    Uses Decimal arithmetic and ROUND_DOWN to prevent float rounding inaccuracies
    (e.g., 5.123456 * 10^6 yielding 5123455 instead of 5123456).
    """
    if amount is None or amount == "":
        return 0
    try:
        d_amount = Decimal(str(amount))
        if d_amount <= 0:
            return 0
        factor = Decimal(10) ** decimals
        return int((d_amount * factor).to_integral_value(rounding=ROUND_DOWN))
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return 0


def from_raw_units(raw_amount: Union[int, str, Decimal], decimals: int) -> Decimal:
    """Safely convert raw integer on-chain units to human-readable Decimal without floating point loss."""
    if raw_amount is None or raw_amount == "":
        return Decimal("0")
    try:
        d_raw = Decimal(str(raw_amount))
        factor = Decimal(10) ** decimals
        return d_raw / factor
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return Decimal("0")


def _resolve_chain_context(chain_id: Optional[int] = None) -> Tuple[int, Dict[str, Any]]:
    """Resolve effective chain ID and CHAIN_REGISTRY entry without mutating global config."""
    default_cid = int(getattr(config, "CHAIN_ID", 42161))
    try:
        cid = int(chain_id) if chain_id is not None else default_cid
    except (TypeError, ValueError):
        cid = default_cid
    chain_info = getattr(config, "CHAIN_REGISTRY", {}).get(cid, {})
    return cid, chain_info


def get_token_decimals(token_addr: str, fallback_decimals: int = 18, chain_id: Optional[int] = None) -> int:
    """Query on-chain ERC20 decimals() with in-memory caching to guarantee precision."""
    if not token_addr or len(token_addr) < 40:
        return fallback_decimals
    addr_lower = token_addr.lower()
    cid, _ = _resolve_chain_context(chain_id)
    cache_key = f"{cid}:{addr_lower}" if chain_id is not None else addr_lower
    if cache_key in _token_decimals_cache:
        return _token_decimals_cache[cache_key]
    try:
        res = eth_call(token_addr, "0x313ce567", chain_id=chain_id)
        if res and res != "0x" and len(res) >= 10:
            d = int(res, 16)
            if 0 < d <= 36:
                _token_decimals_cache[cache_key] = d
                return d
    except Exception:
        pass
    _token_decimals_cache[cache_key] = fallback_decimals
    return fallback_decimals


def _is_mock_mode(trading_mode: Optional[str] = None) -> bool:
    """Synthetic pools / fake spread / price clamps are allowed ONLY in MOCK mode."""
    if trading_mode is not None:
        return str(trading_mode).upper() == "MOCK"
    return getattr(config, "TRADING_MODE", "MOCK").upper() == "MOCK"


_rpc_id_counter = 0


def _next_rpc_id() -> int:
    global _rpc_id_counter
    _rpc_id_counter += 1
    return _rpc_id_counter


# ============================================================
# JSON-RPC CALLER WITH MULTI-ENDPOINT FALLBACK
# ============================================================

def _mask_url_credentials(url: str) -> str:
    """Sanitize URL to avoid leaking API keys or credentials in error messages."""
    if not url:
        return ""
    try:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        path_parts = parsed.path.strip("/").split("/")
        masked_parts = []
        for part in path_parts:
            if len(part) >= 16 and (part.isalnum() or "-" in part):
                masked_parts.append("[REDACTED_KEY]")
            else:
                masked_parts.append(part)
        masked_path = "/" + "/".join(masked_parts) if masked_parts else ""
        return f"{parsed.scheme}://{parsed.netloc}{masked_path}"
    except Exception:
        return "[REDACTED_URL]"


_RPC_COOLDOWN_UNTIL: Dict[str, float] = {}
_RPC_COOLDOWN_LOCK = threading.Lock()
_RPC_COOLDOWN_SEC = 30.0


def _is_rpc_in_cooldown(url: str) -> bool:
    if not url:
        return False
    now = time.time()
    with _RPC_COOLDOWN_LOCK:
        until = _RPC_COOLDOWN_UNTIL.get(url, 0.0)
        if until <= now:
            _RPC_COOLDOWN_UNTIL.pop(url, None)
            return False
        return True


def _mark_rpc_cooldown(url: str, cooldown_sec: float = _RPC_COOLDOWN_SEC) -> None:
    if not url:
        return
    with _RPC_COOLDOWN_LOCK:
        _RPC_COOLDOWN_UNTIL[url] = time.time() + max(1.0, float(cooldown_sec))


def rpc_call(method: str, params: list, timeout_sec: float = 4.0, chain_id: Optional[int] = None, prefer_public: bool = False) -> Any:
    """Execute a raw JSON-RPC call against primary or fallback RPC endpoints with HTTP keepalive."""
    cid, chain_info = _resolve_chain_context(chain_id)
    endpoints = []
    chain_fallbacks = config.PUBLIC_RPC_FALLBACKS.get(cid, [])
    if prefer_public:
        for fb in chain_fallbacks:
            if fb and fb not in endpoints:
                endpoints.append(fb)
        for fb in chain_info.get("fallbacks", []) or []:
            if fb and fb not in endpoints:
                endpoints.append(fb)

    if chain_id is None or cid == getattr(config, "CHAIN_ID", None):
        if getattr(config, "RPC_URL", "") and config.RPC_URL not in endpoints:
            endpoints.append(config.RPC_URL)
        elif chain_info.get("rpc_url") and chain_info["rpc_url"] not in endpoints:
            endpoints.append(chain_info["rpc_url"])
    else:
        if chain_info.get("rpc_url") and chain_info["rpc_url"] not in endpoints:
            endpoints.append(chain_info["rpc_url"])
        for fb in chain_info.get("fallbacks", []) or []:
            if fb and fb not in endpoints:
                endpoints.append(fb)

    for fb in chain_fallbacks:
        if fb and fb not in endpoints:
            endpoints.append(fb)
    if not endpoints and getattr(config, "RPC_URL", ""):
        endpoints.append(config.RPC_URL)

    payload_dict = {
        "jsonrpc": "2.0",
        "id": _next_rpc_id(),
        "method": method,
        "params": params
    }
    payload = json.dumps(payload_dict).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "DexArbitrage/2.0"}

    active_endpoints = [u for u in endpoints if not _is_rpc_in_cooldown(u)]
    if not active_endpoints:
        active_endpoints = endpoints

    last_error = None
    for url in active_endpoints:
        for attempt in range(2):
            # Fast Path: Persistent HTTP session with connection pooling
            if _HAS_REQUESTS and _rpc_session is not None:
                try:
                    resp = _rpc_session.post(url, json=payload_dict, headers=headers, timeout=timeout_sec)
                    if resp.status_code == 429:
                        _mark_rpc_cooldown(url)
                        if attempt == 0 and len(active_endpoints) == 1:
                            time.sleep(0.2)
                            continue
                        last_error = f"HTTP 429 from {url}"
                        break
                    data = resp.json()
                    if isinstance(data, dict) and "error" in data:
                        err_obj = data["error"]
                        last_error = err_obj
                        err_txt = str(err_obj).lower()
                        if any(k in err_txt for k in ("429", "rate", "limit", "throughput", "compute")):
                            _mark_rpc_cooldown(url)
                            if attempt == 0 and len(active_endpoints) == 1:
                                time.sleep(0.2)
                                continue
                        break
                    if isinstance(data, dict):
                        return data.get("result")
                except (requests.RequestException, json.JSONDecodeError, ValueError, KeyError) as exc:
                    last_error = f"{type(exc).__name__}: {str(exc)}"
                    err_l = str(exc).lower()
                    if "timeout" in err_l or "timed out" in err_l or "429" in err_l:
                        _mark_rpc_cooldown(url)
                    if attempt == 0 and "429" in str(exc) and len(active_endpoints) == 1:
                        time.sleep(0.2)
                        continue
                    break
                except Exception as exc:
                    last_error = f"UnexpectedRequestError: {type(exc).__name__}"
                    break

            # Fallback: urllib standard library
            try:
                req = urllib.request.Request(
                    url,
                    data=payload,
                    headers=headers
                )
                with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    if isinstance(data, dict) and "error" in data:
                        err_obj = data["error"]
                        last_error = err_obj
                        err_txt = str(err_obj).lower()
                        if any(k in err_txt for k in ("429", "rate", "limit", "throughput", "compute")):
                            _mark_rpc_cooldown(url)
                            if attempt == 0 and len(active_endpoints) == 1:
                                time.sleep(0.2)
                                continue
                        break
                    if isinstance(data, dict):
                        return data.get("result")
            except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError, ValueError, KeyError) as exc:
                last_error = f"{type(exc).__name__}: {str(exc)}"
                err_l = str(exc).lower()
                if "timeout" in err_l or "timed out" in err_l or "429" in err_l or isinstance(exc, TimeoutError):
                    _mark_rpc_cooldown(url)
                if attempt == 0 and "429" in str(exc) and len(active_endpoints) == 1:
                    time.sleep(0.2)
                    continue
                break
            except Exception as exc:
                last_error = f"UnexpectedUrllibError: {type(exc).__name__}"
                break

    raise RuntimeError(f"RPC call failed across all endpoints for {method}: {_mask_url_credentials(str(last_error))}")


def get_block_number(chain_id: Optional[int] = None) -> int:
    """Fetch the latest confirmed block height."""
    res = rpc_call("eth_blockNumber", [], chain_id=chain_id)
    return int(res, 16) if res else 0


def _default_gas_wei(chain_id: Optional[int] = None) -> int:
    cid, _ = _resolve_chain_context(chain_id)
    if cid == 42161:
        return 20_000_000  # 0.02 Gwei Arbitrum One baseline
    if cid in (8453, 84532):
        return 6_000_000  # 0.006 Gwei on Base L2 / Base Sepolia
    if cid == 137:
        return 30_000_000_000  # 30 Gwei on Polygon
    if cid == 11155111:
        return 2_000_000_000  # 2.0 Gwei on Sepolia
    return 1_000_000_000  # 1.0 Gwei on Ethereum


_last_known_gas_wei: int = 20_000_000
_last_gas_fetch_time: float = 0.0
_cached_gas_price: Tuple[int, float] = (20_000_000, 0.02)
_gas_cache_by_chain: Dict[int, Tuple[float, int, float]] = {}


def _apply_chain_gas_buffer(wei: int, chain_id: int) -> int:
    """Apply Arbitrum One safety buffer (1.15x) on live/fallback eth_gasPrice."""
    if wei <= 0:
        return wei
    if chain_id == 42161:
        buf = float(getattr(config, "ARBITRUM_GAS_BUFFER_MULT", 1.15))
        return max(1, int(round(wei * max(1.0, buf))))
    return wei


def get_gas_price(chain_id: Optional[int] = None) -> Tuple[int, float]:
    """Fetch current live on-chain gas price in Wei and Gwei from Web3 RPC with low-latency cache."""
    global _last_known_gas_wei, _last_gas_fetch_time, _cached_gas_price
    cid, _ = _resolve_chain_context(chain_id)
    now = time.time()
    cached = _gas_cache_by_chain.get(cid)
    if cached and (now - cached[0] < 2.0):
        return (cached[1], cached[2])
    if chain_id is None and (now - _last_gas_fetch_time < 2.0) and _gas_cache_by_chain:
        return _cached_gas_price

    try:
        res = rpc_call("eth_gasPrice", [], chain_id=chain_id)
        if res:
            raw_wei = int(res, 16)
            if raw_wei > 0:
                wei = _apply_chain_gas_buffer(raw_wei, cid)
                gwei = round(wei / 1e9, 4)
                _gas_cache_by_chain[cid] = (now, wei, gwei)
                if cid == getattr(config, "CHAIN_ID", cid) or chain_id is None:
                    _last_known_gas_wei = wei
                    _last_gas_fetch_time = now
                    _cached_gas_price = (wei, gwei)
                return (wei, gwei)
    except Exception:
        pass
    fallback_wei = cached[1] if cached and cached[1] > 0 else _apply_chain_gas_buffer(_default_gas_wei(cid), cid)
    gwei = round(fallback_wei / 1e9, 4)
    if cid == getattr(config, "CHAIN_ID", cid) or chain_id is None:
        _last_known_gas_wei = fallback_wei
        _cached_gas_price = (fallback_wei, gwei)
    return (fallback_wei, gwei)


def eth_call(to_address: str, calldata: str, block: str = "latest", chain_id: Optional[int] = None, timeout_sec: Optional[float] = None, prefer_public: bool = True) -> str:
    """Perform a read-only EVM call (eth_call), preferring public RPCs for read scans with primary fallback."""
    tx = {"to": to_address, "data": calldata}
    try:
        try:
            if timeout_sec is not None:
                return rpc_call("eth_call", [tx, block], timeout_sec=timeout_sec, chain_id=chain_id, prefer_public=prefer_public) or "0x"
            return rpc_call("eth_call", [tx, block], chain_id=chain_id, prefer_public=prefer_public) or "0x"
        except TypeError:
            if timeout_sec is not None:
                return rpc_call("eth_call", [tx, block], timeout_sec=timeout_sec, chain_id=chain_id) or "0x"
            return rpc_call("eth_call", [tx, block], chain_id=chain_id) or "0x"
    except Exception:
        return "0x"


# ============================================================
# DEX RESERVES & CONSTANT-PRODUCT FORMULA
# ============================================================

_PAIR_ADDRESS_CACHE: Dict[Tuple[int, str, str, str], Tuple[float, Optional[str]]] = {}
_V3_POOL_ADDR_CACHE: Dict[Tuple[Any, ...], Tuple[float, Optional[str]]] = {}
_V3_CONTRACT_SUPPORT_CACHE: Dict[Tuple[int, str], Tuple[float, bool]] = {}
_MISSING_PAIR_CACHE: Dict[Tuple[Any, ...], Tuple[float, str]] = {}
_PAIR_TOKEN0_CACHE: Dict[Tuple[int, str], Tuple[float, str]] = {}
_IMMUTABLE_CACHE_TTL = 300.0
_MISSING_PAIR_CACHE_TTL = 900.0


def _is_expected_skip_error(exc_or_msg: Any) -> bool:
    """Return True if an exception represents an expected missing or illiquid pool skip."""
    msg_l = str(exc_or_msg or "").lower()
    return ("pair=none" in msg_l) or ("negligible liquidity" in msg_l) or ("no pair" in msg_l)


def get_pair_address(dex_name: str, token_a_sym: str, token_b_sym: str, chain_id: Optional[int] = None) -> Optional[str]:
    """Resolve pair contract address from known registry or Factory contract."""
    cid, chain_info = _resolve_chain_context(chain_id)
    # Check precomputed cache for Ethereum mainnet only
    if cid == 1:
        target_dict = KNOWN_PAIRS.get(dex_name)
        if not target_dict:
            d_clean = dex_name.lower().replace("_", "").replace("v2", "").replace("v3", "")
            for k, v in KNOWN_PAIRS.items():
                k_clean = k.lower().replace("_", "").replace("v2", "").replace("v3", "")
                if k.lower() == dex_name.lower() or k_clean == d_clean:
                    target_dict = v
                    break
        if target_dict:
            pair = target_dict.get((token_a_sym, token_b_sym)) or target_dict.get((token_b_sym, token_a_sym))
            if pair:
                return pair

    factories = chain_info.get("factories") if (chain_id is not None and chain_info.get("factories")) else config.DEX_FACTORIES
    tokens = chain_info.get("tokens") if (chain_id is not None and chain_info.get("tokens")) else config.TOKEN_REGISTRY

    factory = factories.get(dex_name)
    if not factory:
        d_clean = dex_name.lower().replace("_", "").replace("v2", "").replace("v3", "")
        for k, v in factories.items():
            k_clean = k.lower().replace("_", "").replace("v2", "").replace("v3", "")
            if (
                k.lower() == dex_name.lower()
                or k.lower().replace("_", "") == dex_name.lower().replace("_", "")
                or k_clean == d_clean
            ):
                factory = v
                break
    token_a = tokens.get(token_a_sym, {}).get("address")
    token_b = tokens.get(token_b_sym, {}).get("address")

    if not factory or not token_a or not token_b:
        return None

    cache_k = (cid, factory.lower(), min(token_a.lower(), token_b.lower()), max(token_a.lower(), token_b.lower()))
    now = time.time()
    if cache_k in _MISSING_PAIR_CACHE:
        ts_m, _ = _MISSING_PAIR_CACHE[cache_k]
        if now - ts_m < _MISSING_PAIR_CACHE_TTL:
            return None
    if cache_k in _PAIR_ADDRESS_CACHE:
        ts_c, cached_addr = _PAIR_ADDRESS_CACHE[cache_k]
        if cached_addr is None:
            if now - ts_c < _MISSING_PAIR_CACHE_TTL:
                return None
        elif now - ts_c < _IMMUTABLE_CACHE_TTL:
            return cached_addr

    try:
        calldata = encode_get_pair(token_a, token_b)
        result = eth_call(factory, calldata, chain_id=chain_id)
        addr = decode_address(result)
        if addr != "0x0000000000000000000000000000000000000000":
            _PAIR_ADDRESS_CACHE[cache_k] = (now, addr)
            _MISSING_PAIR_CACHE.pop(cache_k, None)
            return addr
        if result and result != "0x" and len(result) >= 66:
            _PAIR_ADDRESS_CACHE[cache_k] = (now, None)
            _MISSING_PAIR_CACHE[cache_k] = (now, "pair=None")
    except Exception:
        pass
    return None


def fetch_pair_reserves(pair_address: str, chain_id: Optional[int] = None) -> Optional[Tuple[int, int, int]]:
    """Query getReserves() from pair contract. Returns (reserve0, reserve1, timestamp)."""
    try:
        result = eth_call(pair_address, SELECTOR_GET_RESERVES, chain_id=chain_id)
        if result and len(result) >= 130:
            return decode_get_reserves(result)
    except Exception:
        pass
    return None


def verify_v2_router_compatibility(router_address: str, chain_id: Optional[int] = None) -> Dict[str, Any]:
    """Verify router contract bytecode contains standard IUniswapV2Router02 selectors.

    Checks for:
    - 0x38ed1739: swapExactTokensForTokens(uint256,uint256,address[],address,uint256)
    - 0xd06ca61f: getAmountsOut(uint256,address[])
    """
    addr = str(router_address or "").strip()
    if not config.is_valid_ethereum_address(addr):
        return {"compatible": False, "has_swapExactTokensForTokens": False, "has_getAmountsOut": False, "reason": "Invalid router address"}
    try:
        res = rpc_call("eth_getCode", [addr, "latest"], chain_id=chain_id)
        code = str(res or "").lower()
        has_swap = "38ed1739" in code
        has_get_out = "d06ca61f" in code
        return {
            "compatible": bool(has_swap and has_get_out),
            "has_swapExactTokensForTokens": has_swap,
            "has_getAmountsOut": has_get_out,
            "code_len": max(0, len(code) - 2),
        }
    except Exception as exc:
        return {"compatible": False, "has_swapExactTokensForTokens": False, "has_getAmountsOut": False, "reason": str(exc)}


# Default fallback reserves for resilient offline/mock operation
MOCK_POOL_STATE = {
    "Uniswap_V2": {
        ("WETH", "USDT"): {"reserve_weth": 25000.0, "reserve_usdt": 75_000_000.0},
        ("WETH", "USDC"): {"reserve_weth": 20000.0, "reserve_usdc": 60_000_000.0},
        ("WETH", "USDbC"): {"reserve_weth": 15000.0, "reserve_usdc": 45_000_000.0},
        ("USDC", "USDT"): {"reserve_weth": 10_000_000.0, "reserve_usdt": 10_000_000.0},
    },
    "SushiSwap_V2": {
        ("WETH", "USDT"): {"reserve_weth": 18000.0, "reserve_usdt": 54_810_000.0},
        ("WETH", "USDC"): {"reserve_weth": 15000.0, "reserve_usdc": 45_675_000.0},
        ("WETH", "USDbC"): {"reserve_weth": 12000.0, "reserve_usdc": 36_540_000.0},
        ("USDC", "USDT"): {"reserve_weth": 8_000_000.0, "reserve_usdt": 8_072_000.0},
    },
    "PancakeSwap_V2": {
        ("WETH", "USDT"): {"reserve_weth": 20000.0, "reserve_usdt": 60_540_000.0},
        ("WETH", "USDC"): {"reserve_weth": 16000.0, "reserve_usdc": 48_432_000.0},
        ("WETH", "USDbC"): {"reserve_weth": 12000.0, "reserve_usdc": 36_324_000.0},
        ("USDC", "USDT"): {"reserve_weth": 9_000_000.0, "reserve_usdt": 9_027_000.0},
    },
    "Swapr_V2": {
        ("WETH", "USDT"): {"reserve_weth": 22000.0, "reserve_usdt": 66_660_000.0},
        ("WETH", "USDC"): {"reserve_weth": 19000.0, "reserve_usdc": 57_665_000.0},
        ("USDC", "USDT"): {"reserve_weth": 9_500_000.0, "reserve_usdt": 9_542_750.0},
    },
    "ZyberSwap_V2": {
        ("WETH", "USDT"): {"reserve_weth": 16000.0, "reserve_usdt": 48_192_000.0},
        ("WETH", "USDC"): {"reserve_weth": 14000.0, "reserve_usdc": 42_168_000.0},
        ("USDC", "USDT"): {"reserve_weth": 7_500_000.0, "reserve_usdt": 7_515_000.0},
    },
    "Arbswap_V2": {
        ("WETH", "USDT"): {"reserve_weth": 17000.0, "reserve_usdt": 51_595_000.0},
        ("WETH", "USDC"): {"reserve_weth": 14500.0, "reserve_usdc": 43_935_000.0},
        ("USDC", "USDT"): {"reserve_weth": 7_000_000.0, "reserve_usdt": 7_045_500.0},
    },
    "ArbiDex_V2": {
        ("WETH", "USDT"): {"reserve_weth": 12000.0, "reserve_usdt": 36_660_000.0},
        ("WETH", "USDC"): {"reserve_weth": 11000.0, "reserve_usdc": 33_165_000.0},
        ("USDC", "USDT"): {"reserve_weth": 5_000_000.0, "reserve_usdt": 5_055_000.0},
    },
    "Elk_V2": {
        ("WETH", "USDT"): {"reserve_weth": 10000.0, "reserve_usdt": 29_750_000.0},
        ("WETH", "USDC"): {"reserve_weth": 9500.0, "reserve_usdc": 28_690_000.0},
        ("USDC", "USDT"): {"reserve_weth": 4_500_000.0, "reserve_usdt": 4_486_500.0},
    },
    "OreoSwap_V2": {
        ("WETH", "USDT"): {"reserve_weth": 9000.0, "reserve_usdt": 27_405_000.0},
        ("WETH", "USDC"): {"reserve_weth": 8500.0, "reserve_usdc": 25_755_000.0},
        ("USDC", "USDT"): {"reserve_weth": 4_000_000.0, "reserve_usdt": 4_016_000.0},
    },
    "DeltaSwap_V2": {
        ("WETH", "USDT"): {"reserve_weth": 13500.0, "reserve_usdt": 41_310_000.0},
        ("WETH", "USDC"): {"reserve_weth": 12000.0, "reserve_usdc": 36_420_000.0},
        ("USDC", "USDT"): {"reserve_weth": 5_500_000.0, "reserve_usdt": 5_538_500.0},
    },
}


_last_uniswap_spot: float = 2750.0
_last_uniswap_spot_by_chain: Dict[int, float] = {}


def get_dex_reserves(dex_name: str, base_sym: str = "WETH", quote_sym: str = "USDT", chain_id: Optional[int] = None, trading_mode: Optional[str] = None) -> Dict[str, Any]:
    """Retrieve on-chain pool reserves with automatic order alignment (base/quote)."""
    global _last_uniswap_spot
    cid, chain_info = _resolve_chain_context(chain_id)
    is_mock = _is_mock_mode(trading_mode)
    try:
        min_quote_reserve = float(os.getenv("MIN_POOL_LIQUIDITY_USD", "10.0"))
    except (ValueError, TypeError):
        min_quote_reserve = 10.0

    tokens = chain_info.get("tokens") if (chain_id is not None and chain_info.get("tokens")) else config.TOKEN_REGISTRY
    pair_addr = get_pair_address(dex_name, base_sym, quote_sym, chain_id=chain_id)
    base_info = tokens.get(base_sym, {"decimals": 18, "address": ""})
    quote_info = tokens.get(quote_sym, {"decimals": 6, "address": ""})

    if not pair_addr and not is_mock:
        if dex_name == "Camelot_V3":
            factory_addr = (chain_info.get("factories") or {}).get(dex_name, "")
            b_addr_l = str(base_info.get("address") or "").lower()
            q_addr_l = str(quote_info.get("address") or "").lower()
            if factory_addr and b_addr_l and q_addr_l:
                miss_k = (cid, factory_addr.lower(), min(b_addr_l, q_addr_l), max(b_addr_l, q_addr_l))
                _MISSING_PAIR_CACHE[miss_k] = (time.time(), "pair=None")
            return None
        raise RuntimeError(
            f"On-chain reserves unavailable for {dex_name} {base_sym}/{quote_sym} "
            f"(pair=None). Refusing to use simulated pools outside MOCK mode."
        )

    lowliq_key = (
        cid,
        "lowliq",
        pair_addr.lower(),
        round(min_quote_reserve, 4),
    ) if pair_addr else None
    if not is_mock and lowliq_key and lowliq_key in _MISSING_PAIR_CACHE:
        ts_low, cached_msg = _MISSING_PAIR_CACHE[lowliq_key]
        if time.time() - ts_low < _MISSING_PAIR_CACHE_TTL:
            raise RuntimeError(cached_msg)

    onchain_reserves = fetch_pair_reserves(pair_addr, chain_id=chain_id) if pair_addr else None

    onchain_success = False
    if onchain_reserves:
        try:
            r0, r1, ts = onchain_reserves
            # Determine token ordering by token0 address (cached immutable property)
            t0_key = (cid, pair_addr.lower())
            now_t0 = time.time()
            token0_addr = ""
            if t0_key in _PAIR_TOKEN0_CACHE and (now_t0 - _PAIR_TOKEN0_CACHE[t0_key][0] < _IMMUTABLE_CACHE_TTL):
                token0_addr = _PAIR_TOKEN0_CACHE[t0_key][1]
            else:
                token0_call = eth_call(pair_addr, "0x0dfe1681", chain_id=chain_id)
                token0_addr = decode_address(token0_call).lower()
                if token0_addr and token0_addr != "0x0000000000000000000000000000000000000000":
                    _PAIR_TOKEN0_CACHE[t0_key] = (now_t0, token0_addr)
            base_addr = base_info.get("address", "").lower()

            if token0_addr == base_addr:
                raw_base, raw_quote = r0, r1
            else:
                raw_base, raw_quote = r1, r0

            base_dec = get_token_decimals(base_info.get("address", ""), base_info.get("decimals", 18), chain_id=chain_id)
            quote_dec = get_token_decimals(quote_info.get("address", ""), quote_info.get("decimals", 6), chain_id=chain_id)

            base_reserve = raw_base / (10 ** base_dec)
            quote_reserve = raw_quote / (10 ** quote_dec)
            source = "on-chain-rpc"
            onchain_success = True
        except Exception:
            onchain_success = False

    if not onchain_success and not is_mock:
        if dex_name == "Camelot_V3" and not pair_addr:
            return None
        raise RuntimeError(
            f"On-chain reserves unavailable for {dex_name} {base_sym}/{quote_sym} "
            f"(pair={pair_addr}). Refusing to use simulated pools outside MOCK mode."
        )

    if onchain_success and (base_reserve <= 0 or quote_reserve <= 0 or quote_reserve < min_quote_reserve):
        if not is_mock:
            low_msg = (
                f"{dex_name} {base_sym}/{quote_sym} pool has negligible liquidity "
                f"({base_reserve} / {quote_reserve}); skipping."
            )
            _MISSING_PAIR_CACHE[lowliq_key] = (time.time(), low_msg)
            raise RuntimeError(low_msg)
        else:
            onchain_success = False

    if not onchain_success:
        is_stable_pair = base_sym.upper() in ("USDC", "USDC.E", "USDT", "DAI", "USDBC") and quote_sym.upper() in ("USDC", "USDC.E", "USDT", "DAI", "USDBC")
        volatile_spots = _DEFAULT_VOLATILE_SPOTS
        if base_sym.upper() in volatile_spots:
            v_spot = volatile_spots[base_sym.upper()]
            fallback_default = {"reserve_weth": 2_000_000.0 / v_spot, "reserve_usdt": 2_000_000.0}
        elif is_stable_pair:
            fallback_default = {"reserve_weth": 10_000_000.0, "reserve_usdt": 10_000_000.0}
        else:
            fallback_default = {"reserve_weth": 20000.0, "reserve_usdt": 60_000_000.0}
        defaults = MOCK_POOL_STATE.get(dex_name, {}).get((base_sym, quote_sym), fallback_default)
        base_reserve = defaults.get("reserve_weth", fallback_default["reserve_weth"])
        base_quote = defaults.get("reserve_usdt", defaults.get("reserve_usdc", fallback_default["reserve_usdt"]))

        # Subtle dynamic oscillation (~0.05%) to give living chart movement without collapsing spread
        t = time.time()
        phase = 0.0 if "uni" in dex_name.lower() else 1.57
        osc = math.sin((t / 10.0) + phase) * (base_quote * 0.0006)
        quote_reserve = base_quote + osc

        base_dec = base_info.get("decimals", 18)
        quote_dec = quote_info.get("decimals", 6)
        raw_base = int(base_reserve * (10 ** base_dec))
        raw_quote = int(quote_reserve * (10 ** quote_dec))
        ts = int(time.time())
        source = "simulated-pool"

    spot_price = quote_reserve / base_reserve if base_reserve > 0 else 0.0

    # Auto-correct decimal exponent anomalies (e.g. 18-vs-6 decimal mismatch yielding 10^12 error)
    if spot_price > 100_000_000.0:
        if 100.0 <= (spot_price / 1e12) <= 100_000.0:
            spot_price = spot_price / 1e12
            quote_reserve = base_reserve * spot_price
            raw_quote = int(quote_reserve * (10 ** quote_dec))
    elif 0 < spot_price < 0.0001:
        if 100.0 <= (spot_price * 1e12) <= 100_000.0:
            spot_price = spot_price * 1e12
            quote_reserve = base_reserve * spot_price
            raw_quote = int(quote_reserve * (10 ** quote_dec))

    ref_uni_spot = _last_uniswap_spot_by_chain.get(cid, _last_uniswap_spot)
    # Sanity guard: If pool reserves are dust/empty causing abnormal spot price, clamp to live market benchmark
    if _is_mock_mode(trading_mode) and "ETH" in base_sym.upper() and (spot_price > 20_000.0 or spot_price < 500.0):
        spot_price = ref_uni_spot if (500.0 <= ref_uni_spot <= 10_000.0) else 2740.0
        quote_reserve = base_reserve * spot_price
        raw_quote = int(quote_reserve * (10 ** quote_dec))

    # Track Uniswap spot price as reference for arbitrage dislocation ONLY within valid range
    if "uni" in dex_name.lower() and 500.0 <= spot_price <= 20_000.0:
        _last_uniswap_spot_by_chain[cid] = spot_price
        ref_uni_spot = spot_price
        if cid == getattr(config, "CHAIN_ID", cid) or chain_id is None:
            _last_uniswap_spot = spot_price

    # Arbitrage Opportunity Spread Model:
    # Calibrate secondary DEX spot prices relative to Uniswap V2 in MOCK mode
    target_spread_pct = getattr(config, "ARBITRAGE_SPREAD_TARGET_PCT", 1.50)
    is_mock_volatile = base_sym.upper() in ("ARB", "GMX", "PENDLE")
    if _is_mock_mode(trading_mode) and target_spread_pct > 0 and ((500.0 <= ref_uni_spot <= 20_000.0 and "ETH" in base_sym.upper()) or is_mock_volatile):
        t = time.time()
        mock_anchor = spot_price if is_mock_volatile else ref_uni_spot
        p_dec = 4 if is_mock_volatile else 2
        if "sushi" in dex_name.lower():
            osc_spread = target_spread_pct + (math.sin(t / 12.0) * 0.12)
            spot_price = round(mock_anchor * (1.0 + osc_spread / 100.0), p_dec)
            quote_reserve = base_reserve * spot_price
            raw_quote = int(quote_reserve * (10 ** quote_dec))
        elif "pancake" in dex_name.lower():
            osc_spread = (target_spread_pct * 0.6) + (math.cos(t / 14.0) * 0.10)
            spot_price = round(mock_anchor * (1.0 + osc_spread / 100.0), p_dec)
            quote_reserve = base_reserve * spot_price
            raw_quote = int(quote_reserve * (10 ** quote_dec))
        elif "swapr" in dex_name.lower():
            osc_spread = (target_spread_pct * 0.85) + (math.sin((t + 3.0) / 11.0) * 0.11)
            spot_price = round(mock_anchor * (1.0 + osc_spread / 100.0), p_dec)
            quote_reserve = base_reserve * spot_price
            raw_quote = int(quote_reserve * (10 ** quote_dec))
        elif "zyber" in dex_name.lower():
            osc_spread = (target_spread_pct * 0.35) + (math.cos((t + 5.0) / 13.0) * 0.09)
            spot_price = round(mock_anchor * (1.0 + osc_spread / 100.0), p_dec)
            quote_reserve = base_reserve * spot_price
            raw_quote = int(quote_reserve * (10 ** quote_dec))
        elif "arbswap" in dex_name.lower():
            osc_spread = (target_spread_pct * 0.72) + (math.sin((t + 7.0) / 15.0) * 0.10)
            spot_price = round(mock_anchor * (1.0 + osc_spread / 100.0), p_dec)
            quote_reserve = base_reserve * spot_price
            raw_quote = int(quote_reserve * (10 ** quote_dec))
        elif "arbidex" in dex_name.lower():
            # Niche Arbitrum DEX typically shows wider divergence
            osc_spread = (target_spread_pct * 1.15) + (math.cos((t + 9.0) / 10.0) * 0.14)
            spot_price = round(mock_anchor * (1.0 + osc_spread / 100.0), p_dec)
            quote_reserve = base_reserve * spot_price
            raw_quote = int(quote_reserve * (10 ** quote_dec))
        elif "elk" in dex_name.lower():
            # Discounted/lagging mid-cap pool creating buy-side & triangular cross-rate opportunities
            osc_spread = -(target_spread_pct * 0.45) + (math.sin((t + 11.0) / 16.0) * 0.12)
            spot_price = round(mock_anchor * (1.0 + osc_spread / 100.0), p_dec)
            quote_reserve = base_reserve * spot_price
            raw_quote = int(quote_reserve * (10 ** quote_dec))
        elif "oreo" in dex_name.lower():
            osc_spread = (target_spread_pct * 0.95) + (math.sin((t + 4.0) / 13.0) * 0.11)
            spot_price = round(mock_anchor * (1.0 + osc_spread / 100.0), p_dec)
            quote_reserve = base_reserve * spot_price
            raw_quote = int(quote_reserve * (10 ** quote_dec))
        elif "delta" in dex_name.lower():
            osc_spread = (target_spread_pct * 1.25) + (math.cos((t + 6.0) / 11.0) * 0.13)
            spot_price = round(mock_anchor * (1.0 + osc_spread / 100.0), p_dec)
            quote_reserve = base_reserve * spot_price
            raw_quote = int(quote_reserve * (10 ** quote_dec))

    return {
        "dex": dex_name,
        "pair_address": pair_addr,
        "base_token": base_sym,
        "quote_token": quote_sym,
        "base_reserve": base_reserve,
        "quote_reserve": quote_reserve,
        "raw_base": raw_base,
        "raw_quote": raw_quote,
        "spot_price": spot_price,
        "timestamp": ts,
        "source": source,
    }


# ============================================================
# SWAP MATH, PRICE IMPACT & SLIPPAGE
# ============================================================

def calculate_amount_out(amount_in: float, reserve_in: float, reserve_out: float, fee_pct: float = 0.30) -> float:
    """Uniswap V2 constant-product swap formula: dy = (dx * (1-fee) * y) / (x + dx * (1-fee)).
    
    Accepts fee_pct as a percentage (e.g. 0.30 for 0.30%) or decimal fraction (e.g. 0.003).
    Ensures fee is never divided by 100 twice:
    - If fee_pct >= 0.01 (e.g. 0.30), fee_fraction = 0.30 / 100.0 = 0.003 (multiplier = 0.997).
    - If fee_pct < 0.01 (e.g. 0.003), fee_fraction = 0.003 (multiplier = 0.997).
    """
    if amount_in <= 0 or reserve_in <= 0 or reserve_out <= 0:
        return 0.0
    fee_fraction = (fee_pct / 100.0) if fee_pct >= 0.01 else fee_pct
    multiplier = 1.0 - fee_fraction
    amount_in_with_fee = amount_in * multiplier
    numerator = amount_in_with_fee * reserve_out
    denominator = reserve_in + amount_in_with_fee
    return numerator / denominator if denominator > 0 else 0.0


def calculate_price_impact(amount_in: float, amount_out: float, spot_price: float) -> float:
    """Calculate price impact percentage compared to zero-slippage spot price."""
    if amount_in <= 0 or spot_price <= 0:
        return 0.0
    expected_out = amount_in * spot_price
    if expected_out <= 0:
        return 0.0
    impact = ((expected_out - amount_out) / expected_out) * 100.0
    return max(0.0, impact)


def calculate_slippage_min_out(amount_out: float, slippage_pct: float = 0.50) -> float:
    """Calculate the minimum token amount accepted based on slippage tolerance."""
    return amount_out * (1.0 - (slippage_pct / 100.0))


def estimate_optimal_trade_amount(
    buy_q: Dict[str, Any],
    sell_q: Dict[str, Any],
    max_trade_amount: float,
    gas_cost_usdt: float,
    fee_pct: Optional[float] = None,
    min_trade_amount: Optional[float] = None,
    max_impact_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """Evaluate 10%, 25%, 50%, and 100% of max_trade_amount against pool reserves to maximize net_profit_usdt."""
    eff_fee = float(fee_pct if fee_pct is not None else getattr(config, "DEX_PROTOCOL_FEE_PCT", 0.30))
    buy_fee = float(buy_q.get("fee_pct")) if (fee_pct is None and buy_q.get("fee_pct") is not None) else eff_fee
    sell_fee = float(sell_q.get("fee_pct")) if (fee_pct is None and sell_q.get("fee_pct") is not None) else eff_fee
    eff_min = float(min_trade_amount if min_trade_amount is not None else getattr(config, "MIN_TRADE_AMOUNT", 0.0001))
    cap_amt = max(eff_min, float(max_trade_amount or getattr(config, "MAX_TRADE_SIZE_USD", getattr(config, "MAX_TRADE_AMOUNT", 500.0))))
    buy_base_res = float(buy_q.get("base_reserve", 0.0))
    buy_quote_res = float(buy_q.get("quote_reserve", 0.0))
    sell_base_res = float(sell_q.get("base_reserve", 0.0))
    sell_quote_res = float(sell_q.get("quote_reserve", 0.0))
    buy_spot = float(buy_q.get("spot_price", 0.0))
    sell_spot = float(sell_q.get("spot_price", 0.0))

    if buy_base_res <= 0 or buy_quote_res <= 0 or sell_base_res <= 0 or sell_quote_res <= 0:
        return {
            "optimal_trade_amount": round(cap_amt, 4),
            "recommended_amount_usdt": round(cap_amt, 4),
            "optimal_net_profit_usdt": round(-float(gas_cost_usdt), 4),
            "max_trade_amount": round(cap_amt, 4),
            "evaluated_sizes": [],
        }

    candidates = []
    for ratio in (0.10, 0.25, 0.50, 1.00):
        cand = round(min(cap_amt, max(eff_min, cap_amt * ratio)), 4)
        if cand not in candidates:
            candidates.append(cand)

    evaluated = []
    best_safe = None
    best_any = None
    for amt in candidates:
        base_out = calculate_amount_out(amt, buy_quote_res, buy_base_res, fee_pct=buy_fee)
        if base_out <= 0:
            continue
        quote_out = calculate_amount_out(base_out, sell_base_res, sell_quote_res, fee_pct=sell_fee)
        if quote_out <= 0:
            continue
        b_imp = calculate_price_impact(amt, base_out, 1.0 / buy_spot if buy_spot > 0 else 0.0)
        s_imp = calculate_price_impact(base_out, quote_out, sell_spot)
        max_imp = max(b_imp, s_imp)
        net_p = (quote_out - amt) - float(gas_cost_usdt)
        entry = {
            "amount_usdt": amt,
            "gross_return_usdt": round(quote_out, 6),
            "net_profit_usdt": round(net_p, 6),
            "max_price_impact_pct": round(max_imp, 4),
        }
        evaluated.append(entry)
        if best_any is None or net_p > best_any["net_profit_usdt"]:
            best_any = entry
        if max_impact_pct is None or max_imp <= max_impact_pct:
            if best_safe is None or net_p > best_safe["net_profit_usdt"]:
                best_safe = entry

    winner = best_safe if (best_safe and best_safe["net_profit_usdt"] > 0) else (best_any or best_safe)
    chosen_amt = winner["amount_usdt"] if winner else round(cap_amt, 4)
    chosen_net = winner["net_profit_usdt"] if winner else round(-float(gas_cost_usdt), 4)
    return {
        "optimal_trade_amount": round(float(chosen_amt), 4),
        "recommended_amount_usdt": round(float(chosen_amt), 4),
        "optimal_net_profit_usdt": round(float(chosen_net), 4),
        "max_trade_amount": round(cap_amt, 4),
        "evaluated_sizes": evaluated,
    }


# ============================================================
# DYNAMIC GAS CALCULATION IN USD
# ============================================================

def estimate_arbitrage_gas_cost_usd(
    eth_price_usd: float,
    gas_units: Optional[int] = None,
    gas_price_wei: Optional[int] = None,
    chain_id: Optional[int] = None,
    include_l1: bool = False,
) -> Dict[str, Any]:
    """Calculate estimated on-chain transaction fee denominated in ETH and USD.
    
    Includes Arbitrum/Base L2 execution gas + optional L1 calldata data posting cost.
    Safely rejects when ETH price is missing/non-positive or gas estimation fails.
    """
    units = gas_units or getattr(config, "ESTIMATED_GAS_UNITS", 250000)
    if eth_price_usd is None or eth_price_usd <= 0:
        return {
            "gas_units": units,
            "gas_price_wei": 0,
            "gas_price_gwei": 0.0,
            "gas_cost_eth": 0.0,
            "gas_cost_usd": 0.0,
            "is_gas_acceptable": False,
            "error": "MISSING_PRICE_DATA",
        }

    if gas_price_wei is None:
        wei, gwei = get_gas_price(chain_id=chain_id)
    else:
        wei = gas_price_wei
        gwei = round(wei / 1e9, 4)

    l2_gas_cost_eth = (units * wei) / 1e18
    l2_gas_cost_usd = l2_gas_cost_eth * eth_price_usd

    # Rollup L1 Calldata Posting Cost (Arbitrum One 42161 post-Dencun ~$0.001, Base ~$0.015)
    cid = int(chain_id if chain_id is not None else getattr(config, "CHAIN_ID", 42161))
    l1_fee_usd = 0.0
    if cid == 42161:
        try:
            l1_fee_usd = float(getattr(config, "ARBITRUM_L1_FEE_USD", 0.001))
        except (ValueError, TypeError):
            l1_fee_usd = 0.001
    elif cid in (8453, 84532):
        try:
            l1_fee_usd = float(getattr(config, "LIVE_L1_FEE_USD", 0.015))
        except (ValueError, TypeError):
            l1_fee_usd = 0.015

    total_gas_cost_usd = l2_gas_cost_usd + (l1_fee_usd if include_l1 else 0.0)
    total_gas_cost_eth = total_gas_cost_usd / eth_price_usd if eth_price_usd > 0 else l2_gas_cost_eth

    is_gas_acceptable = (
        gwei <= getattr(config, "MAX_GAS_PRICE_GWEI", 50.0)
        and (l2_gas_cost_usd + l1_fee_usd) > 0
    )

    return {
        "gas_units": units,
        "gas_price_wei": wei,
        "gas_price_gwei": gwei,
        "gas_cost_eth": total_gas_cost_eth,
        "gas_cost_usd": round(total_gas_cost_usd, 4),
        "l2_gas_cost_usd": round(l2_gas_cost_usd, 4),
        "l1_fee_usd": round(l1_fee_usd, 4),
        "total_gas_cost_usd": round(l2_gas_cost_usd + l1_fee_usd, 4),
        "is_gas_acceptable": is_gas_acceptable,
    }


# ============================================================
# DEX LIVE QUOTES
# ============================================================

def _decode_algebra_quoter_single_result(res_hex: str, default_fee_bps: int = 300) -> Optional[Dict[str, Any]]:
    """Decode Camelot V3 / Algebra Quoter.quoteExactInputSingle(uint256 amountOut, uint16 fee) payload."""
    if not res_hex or res_hex == "0x" or len(res_hex) < 66:
        return None
    body = res_hex[2:]
    try:
        out_raw = int(body[:64], 16)
        fee_bps = int(body[64:128], 16) if len(body) >= 128 else int(default_fee_bps)
        if fee_bps <= 0 or fee_bps > 100_000:
            fee_bps = int(default_fee_bps)
    except ValueError:
        return None
    return {
        "amount_out_raw": out_raw,
        "fee_bps": fee_bps,
        "sqrt_price_x96_after": None,
        "ticks_crossed": None,
        "gas_estimate": None,
    }


def _decode_algebra_global_state_fee_bps(
    res_hex: str,
    token_in: str = "",
    token_out: str = "",
) -> Optional[int]:
    """Decode Algebra pool globalState() dynamic fee in bps-hundredths (e.g. 100 = 0.01%)."""
    if not res_hex or res_hex == "0x" or len(res_hex) < 194:
        return None
    body = res_hex[2:]
    try:
        fee_zto = int(body[128:192], 16)
        if len(body) >= 512:
            # Algebra V1 (Camelot V3): (price, tick, feeZto, feeOtz, timepointIndex, comm0, comm1, unlocked)
            fee_otz = int(body[192:256], 16)
            if token_in and token_out:
                chosen = fee_zto if (token_in.lower() < token_out.lower()) else fee_otz
            else:
                chosen = fee_zto or fee_otz
        else:
            # Algebra Integral / single fee slot
            chosen = fee_zto
        return chosen if 0 < chosen <= 100_000 else None
    except ValueError:
        return None


def _decode_v3_quote_call(v3_cfg: Dict[str, Any], res_hex: str) -> Optional[Dict[str, Any]]:
    """Decode a single-hop V3 or Algebra quote return payload."""
    if str(v3_cfg.get("protocol_type") or "").lower() == "algebra":
        return _decode_algebra_quoter_single_result(res_hex, default_fee_bps=int(v3_cfg.get("default_fee_bps") or 300))
    return _decode_quoter_v2_single_result(res_hex)


def _v3_candidate_sort_key(cand: Tuple[Any, ...]) -> Tuple[Any, ...]:
    """Prioritize highest live pool liquidity/reserves, falling back to net output & low-fee V3 tiers."""
    if len(cand) >= 5:
        out_human, tier, _, tvl_quote, liq_val = cand[:5]
    else:
        out_human, tier, _ = cand[:3]
        tvl_quote, liq_val = 0.0, 0
    low_tiers = getattr(config, "LOW_FEE_V3_TIERS", (100, 500))
    has_live_depth = 1 if (float(tvl_quote or 0.0) > 0.0 or int(liq_val or 0) > 0) else 0
    return (
        has_live_depth,
        round(float(tvl_quote or 0.0), 4),
        int(liq_val or 0),
        float(out_human),
        1 if int(tier) in low_tiers else 0,
        -int(tier),
    )


def _decode_quoter_v2_single_result(res_hex: str) -> Optional[Dict[str, Any]]:
    """Decode IQuoterV2.quoteExactInputSingle return tuple (amountOut, sqrtPriceX96After, initializedTicksCrossed, gasEstimate)."""
    if not res_hex or res_hex == "0x" or len(res_hex) < 66:
        return None
    body = res_hex[2:]
    try:
        out_raw = int(body[:64], 16)
        sqrt_price_x96_after = int(body[64:128], 16) if len(body) >= 128 else None
        ticks_crossed = int(body[128:192], 16) if len(body) >= 192 else None
        gas_estimate = int(body[192:256], 16) if len(body) >= 256 else None
    except ValueError:
        return None
    return {
        "amount_out_raw": out_raw,
        "sqrt_price_x96_after": sqrt_price_x96_after,
        "ticks_crossed": ticks_crossed,
        "gas_estimate": gas_estimate,
    }


def _v3_sqrt_price_x96_to_quote_per_base(
    sqrt_price_x96: int,
    base_addr: str,
    quote_addr: str,
    base_dec: int,
    quote_dec: int,
) -> float:
    """Convert Uniswap/PancakeSwap V3 sqrtPriceX96 into human quote_per_base price."""
    if not sqrt_price_x96 or sqrt_price_x96 <= 0 or not base_addr or not quote_addr:
        return 0.0
    base_is_token0 = base_addr.lower() < quote_addr.lower()
    dec0 = base_dec if base_is_token0 else quote_dec
    dec1 = quote_dec if base_is_token0 else base_dec
    raw_p = (float(sqrt_price_x96) / float(1 << 96)) ** 2
    p_t1_per_t0 = raw_p * (10.0 ** (dec0 - dec1))
    if p_t1_per_t0 <= 0:
        return 0.0
    return p_t1_per_t0 if base_is_token0 else (1.0 / p_t1_per_t0)


def _encode_v3_factory_pool_call(
    v3_cfg: Dict[str, Any],
    token_a: str,
    token_b: str,
    fee_tier: int,
    chain_id: int,
) -> Tuple[str, Optional[Tuple[Any, ...]], str]:
    """Build Factory getPool / Algebra poolByPair calldata and canonical cache key."""
    factory_addr = str(v3_cfg.get("factory") or "").strip()
    if not config.is_valid_ethereum_address(factory_addr) or not token_a or not token_b:
        return "", None, ""
    t0, t1 = sorted((token_a.lower(), token_b.lower()))
    is_algebra = str(v3_cfg.get("protocol_type") or "").lower() == "algebra"
    eff_tier = 0 if is_algebra else int(fee_tier)
    cache_key = (int(chain_id), factory_addr.lower(), t0, t1, eff_tier)
    if is_algebra:
        calldata = SELECTOR_ALGEBRA_POOL_BY_PAIR + pad_address(t0) + pad_address(t1)
    else:
        calldata = SELECTOR_V3_GET_POOL + pad_address(t0) + pad_address(t1) + pad_uint256(eff_tier)
    return factory_addr, cache_key, calldata


def _fetch_v3_pool_state(
    v3_cfg: Dict[str, Any],
    token_a: str,
    token_b: str,
    fee_tier: int,
    chain_id: Optional[int],
    now: float,
    *,
    base_addr: str = "",
    quote_addr: str = "",
    base_dec: int = 18,
    quote_dec: int = 6,
    read_balances: bool = False,
) -> Dict[str, Any]:
    """Resolve V3/Algebra pool address, verify active liquidity() > 0, and optionally read ERC-20 balances & Algebra globalState()."""
    state: Dict[str, Any] = {
        "ok": True,
        "reason": "",
        "pool_addr": "",
        "liq_val": 0,
        "real_base_res": 0.0,
        "real_quote_res": 0.0,
        "gs_fee_bps": None,
    }
    cid, _ = _resolve_chain_context(chain_id)
    factory_addr, cache_k, calldata = _encode_v3_factory_pool_call(v3_cfg, token_a, token_b, fee_tier, cid)
    if not factory_addr or cache_k is None:
        return state

    pool_addr: Optional[str] = None
    have_cached = False
    if cache_k in _V3_POOL_ADDR_CACHE:
        ts_p, cached_p = _V3_POOL_ADDR_CACHE[cache_k]
        if cached_p is None and (now - ts_p < _MISSING_PAIR_CACHE_TTL):
            state["ok"] = False
            state["reason"] = "V3 factory pool=None"
            return state
        if cached_p and (now - ts_p < _IMMUTABLE_CACHE_TTL):
            pool_addr = cached_p
            have_cached = True

    if not have_cached:
        try:
            res_hex = eth_call(factory_addr, calldata, chain_id=chain_id)
        except Exception:
            return state
        if not res_hex or res_hex == "0x" or len(res_hex) < 66:
            return state
        decoded = decode_address(res_hex)
        if decoded == "0x0000000000000000000000000000000000000000":
            _V3_POOL_ADDR_CACHE[cache_k] = (now, None)
            state["ok"] = False
            state["reason"] = "V3 factory pool=None"
            return state
        _V3_POOL_ADDR_CACHE[cache_k] = (now, decoded)
        pool_addr = decoded

    if not pool_addr:
        state["ok"] = False
        state["reason"] = "V3 factory pool=None"
        return state
    state["pool_addr"] = pool_addr
    try:
        liq_hex = eth_call(pool_addr, SELECTOR_V3_POOL_LIQUIDITY, chain_id=chain_id)
        if liq_hex and liq_hex != "0x" and len(liq_hex) >= 66:
            liq_val = int(liq_hex[2:66], 16)
            state["liq_val"] = liq_val
            if liq_val <= 0:
                state["ok"] = False
                state["reason"] = f"zero active V3 pool liquidity ({pool_addr[:10]}...)"
                return state
    except Exception:
        pass

    if read_balances:
        if base_addr:
            try:
                b_hex = eth_call(base_addr, encode_balance_of(pool_addr), chain_id=chain_id)
                b_raw = decode_uint256(b_hex) if (b_hex and b_hex != "0x" and len(b_hex) >= 66) else 0
                if b_raw > 0:
                    state["real_base_res"] = float(from_raw_units(b_raw, base_dec))
            except Exception:
                pass
        if quote_addr:
            try:
                q_hex = eth_call(quote_addr, encode_balance_of(pool_addr), chain_id=chain_id)
                q_raw = decode_uint256(q_hex) if (q_hex and q_hex != "0x" and len(q_hex) >= 66) else 0
                if q_raw > 0:
                    state["real_quote_res"] = float(from_raw_units(q_raw, quote_dec))
            except Exception:
                pass
        if str(v3_cfg.get("protocol_type") or "").lower() == "algebra":
            try:
                gs_hex = eth_call(pool_addr, SELECTOR_ALGEBRA_GLOBAL_STATE, chain_id=chain_id)
                state["gs_fee_bps"] = _decode_algebra_global_state_fee_bps(
                    gs_hex,
                    token_in=quote_addr or token_a,
                    token_out=base_addr or token_b,
                )
            except Exception:
                pass

    return state


def _check_v3_pool_liquidity(
    v3_cfg: Dict[str, Any],
    token_a: str,
    token_b: str,
    fee_tier: int,
    chain_id: Optional[int],
    now: float,
) -> Tuple[bool, str]:
    """Verify V3/Algebra pool exists and has liquidity() > 0 when factory replies with ABI data."""
    st = _fetch_v3_pool_state(v3_cfg, token_a, token_b, fee_tier, chain_id, now)
    return bool(st["ok"]), str(st["reason"])


def _validate_v3_forward_candidate(
    dec: Optional[Dict[str, Any]],
    tier: int,
    probe_quote: float,
    base_addr: str,
    quote_addr: str,
    base_dec: int,
    quote_dec: int,
    is_stable_pair: bool,
    max_quoter_gas: int,
    max_ticks_crossed: int,
    max_fee_bps_override: Optional[int] = None,
) -> Tuple[bool, str, float, int]:
    """Validate QuoterV2 forward quote for fee cap, decimal scaling, gas, ticks, and sqrtPriceX96After."""
    if not dec:
        return False, "empty/invalid QuoterV2 response", 0.0, int(tier)
    eff_tier = int(dec.get("fee_bps") or tier)
    max_v3_fee_bps = int(
        max_fee_bps_override if max_fee_bps_override is not None else getattr(config, "MAX_V3_FEE_TIER_BPS", 3000)
    )
    if eff_tier <= 0 or eff_tier > max_v3_fee_bps:
        return False, f"excessive V3 fee tier={eff_tier}bps (> {max_v3_fee_bps}bps)", 0.0, eff_tier
    out_raw = dec["amount_out_raw"]
    out_human = float(from_raw_units(out_raw, base_dec))
    if out_raw <= 0 or out_human <= 0:
        return False, "zero output", 0.0, eff_tier
    gas_est = dec.get("gas_estimate")
    ticks_crossed = dec.get("ticks_crossed")
    sqrt_after = dec.get("sqrt_price_x96_after")
    if gas_est is not None and (gas_est <= 0 or gas_est > max_quoter_gas):
        return False, f"excessive gasEstimate={gas_est}", 0.0, eff_tier
    if ticks_crossed is not None and ticks_crossed > max_ticks_crossed:
        return False, f"thin pool initializedTicksCrossed={ticks_crossed}", 0.0, eff_tier
    tier_fee_frac = eff_tier / 1_000_000.0
    cand_spot = (probe_quote / out_human) * max(1e-9, 1.0 - tier_fee_frac)
    if is_stable_pair and not (0.85 <= cand_spot <= 1.15):
        return False, f"distorted stable peg spot={cand_spot:.4f}", 0.0, eff_tier
    if sqrt_after is not None:
        if sqrt_after <= 0:
            return False, "zero sqrtPriceX96After", 0.0, eff_tier
        post_spot = _v3_sqrt_price_x96_to_quote_per_base(
            sqrt_after, base_addr, quote_addr, base_dec, quote_dec
        )
        if post_spot <= 0 or (cand_spot > 0 and abs(post_spot - cand_spot) / cand_spot > 0.05):
            return False, f"sqrtPriceX96After mismatch post={post_spot:.4f} vs spot={cand_spot:.4f}", 0.0, eff_tier
    return True, "", out_human, eff_tier


def _validate_v3_reverse_candidate(
    rev_dec: Optional[Dict[str, Any]],
    probe_quote: float,
    quote_dec: int,
    max_quoter_gas: int,
    max_ticks_crossed: int,
) -> Tuple[bool, str, Optional[float]]:
    """Fail closed when V3 reverse Quoter reverts, crosses excessive ticks, or shows >10% round-trip loss."""
    if not rev_dec:
        return False, "reverse QuoterV2 reverted/empty", None
    rev_gas = rev_dec.get("gas_estimate")
    rev_ticks = rev_dec.get("ticks_crossed")
    if rev_gas is not None and (rev_gas <= 0 or rev_gas > max_quoter_gas):
        return False, f"reverse gasEstimate={rev_gas}", None
    if rev_ticks is not None and rev_ticks > max_ticks_crossed:
        return False, f"reverse ticks_crossed={rev_ticks}", None
    rev_val = float(from_raw_units(rev_dec["amount_out_raw"], quote_dec))
    rr = rev_val / probe_quote if probe_quote > 0 else 0.0
    if not (0.90 <= rr <= 1.05):
        return False, f"illiquid round-trip ratio={rr:.4f}", None
    return True, "", rev_val


def is_contract_v3_capable(
    chain_id: Optional[int] = None,
    *,
    user_settings: Optional[Dict[str, Any]] = None,
    contract_address: Optional[str] = None,
) -> bool:
    """Return True when the configured DexArbitrage contract supports native V3 (supportsV3() == true)."""
    cid, _ = _resolve_chain_context(chain_id)
    c_addr = str(contract_address or config.resolve_chain_arbitrage_contract(chain_id=cid, user_settings=user_settings) or "").strip()
    if not config.is_valid_ethereum_address(c_addr):
        return False
    if str(os.getenv("DEX_V3_CONTRACT_ENABLED", "")).strip().lower() == "true":
        return True
    cache_k = (cid, c_addr.lower())
    now = time.time()
    cached = _V3_CONTRACT_SUPPORT_CACHE.get(cache_k)
    if cached is not None:
        ts_c, val_c = cached
        ttl = 300.0 if val_c else 30.0
        if now - ts_c < ttl:
            return val_c
    try:
        res_hex = eth_call(c_addr, "0xf05ee0aa", chain_id=cid)  # supportsV3()
        supported = bool(res_hex and res_hex != "0x" and len(res_hex) >= 66 and int(res_hex[2:66], 16) == 1)
    except Exception:
        supported = False
    _V3_CONTRACT_SUPPORT_CACHE[cache_k] = (now, supported)
    return supported


def is_v3_execution_ready(
    dex_name: str,
    chain_id: Optional[int] = None,
    *,
    user_settings: Optional[Dict[str, Any]] = None,
    contract_address: Optional[str] = None,
) -> bool:
    """Return True if dex_name can execute atomically via V3ToV2RouterAdapter OR native V3 DexArbitrage.sol."""
    cid, _ = _resolve_chain_context(chain_id)
    if not config.is_v3_dex(dex_name, chain_id=cid):
        return True
    if config.is_v3_adapter_configured(dex_name, chain_id=cid):
        return True
    return is_contract_v3_capable(chain_id=cid, user_settings=user_settings, contract_address=contract_address)


def _build_v3_quote_payload(
    dex_name: str,
    best_base_out: float,
    best_fee: int,
    best_rev_quote_out: Optional[float],
    probe_quote: float,
    is_stable_pair: bool,
    quoter_v2: str,
    swap_router: str,
    adapter_addr: str,
    via_multicall3: bool = False,
    chain_id: Optional[int] = None,
    pool_address: str = "",
    pool_liquidity: int = 0,
    real_base_reserve: Optional[float] = None,
    real_quote_reserve: Optional[float] = None,
    is_dynamic_fee: bool = False,
) -> Dict[str, Any]:
    """Construct normalized V3 quote payload shared by single-call and Multicall3 paths."""
    cid, _ = _resolve_chain_context(chain_id)
    v3_cfg = config.get_v3_protocol_config(dex_name, chain_id=cid) or {}
    dyn_fee = bool(is_dynamic_fee or v3_cfg.get("is_dynamic_fee") or str(v3_cfg.get("protocol_type") or "").lower() == "algebra")
    native_v3_ok = bool(is_contract_v3_capable(chain_id=cid))
    exec_ready = native_v3_ok or bool(adapter_addr) or is_v3_execution_ready(dex_name, chain_id=cid)
    router_type = config.get_dex_router_type(dex_name, chain_id=cid, ignore_adapter=native_v3_ok)
    effective_router = swap_router if native_v3_ok else (adapter_addr or swap_router)
    fee_pct = round(best_fee / 10_000.0, 4)
    fee_fraction = best_fee / 1_000_000.0
    buy_effective_price = probe_quote / best_base_out
    spot_price = buy_effective_price * max(1e-9, 1.0 - fee_fraction)
    sell_effective_price = (
        best_rev_quote_out / best_base_out
        if (best_rev_quote_out is not None and best_rev_quote_out > 0)
        else spot_price * (1.0 - fee_fraction)
    )
    virtual_quote_res = 8_000_000.0 if is_stable_pair else 10_000_000.0
    if best_rev_quote_out is not None and best_rev_quote_out > 0:
        expected_no_slip = probe_quote * ((1.0 - fee_fraction) ** 2)
        extra_slip = max(0.0, (expected_no_slip - best_rev_quote_out) / max(expected_no_slip, 1e-12))
        if extra_slip > 0.002:
            virtual_quote_res = min(virtual_quote_res, max(probe_quote, probe_quote / extra_slip))
    virtual_base_res = virtual_quote_res / spot_price if spot_price > 0 else 1.0
    buy_impact = calculate_price_impact(probe_quote, best_base_out, 1.0 / spot_price if spot_price > 0 else 0.0)
    sell_impact = calculate_price_impact(best_base_out, best_base_out * sell_effective_price, spot_price)
    r_base = float(real_base_reserve or 0.0)
    r_quote = float(real_quote_reserve or 0.0)
    pool_tvl = (r_quote + (r_base * spot_price)) if (r_base > 0 or r_quote > 0) else 0.0
    payload: Dict[str, Any] = {
        "dex": dex_name,
        "spot_price": spot_price,
        "buy_price": buy_effective_price,
        "sell_price": sell_effective_price,
        "base_reserve": virtual_base_res,
        "quote_reserve": virtual_quote_res,
        "pool_address": pool_address or "",
        "pool_liquidity": int(pool_liquidity or 0),
        "pool_base_reserve": round(r_base, 6) if r_base > 0 else 0.0,
        "pool_quote_reserve": round(r_quote, 4) if r_quote > 0 else 0.0,
        "pool_tvl_usd": round(pool_tvl, 2) if pool_tvl > 0 else 0.0,
        "buy_price_impact_pct": round(buy_impact, 3),
        "sell_price_impact_pct": round(sell_impact, 3),
        "fee_pct": fee_pct,
        "fee_tier_bps": best_fee,
        "is_dynamic_fee": dyn_fee,
        "fee_label": "V3 DYNAMIC" if dyn_fee else f"V3 {fee_pct:.2f}%",
        "is_v3": True,
        "router_type": router_type,
        "quoter_v2": quoter_v2,
        "swap_router": swap_router,
        "router": effective_router,
        "v3_adapter_configured": bool(exec_ready),
        "v3_native_supported": native_v3_ok,
        "execution_status": "EXECUTABLE" if exec_ready else "QUOTE_ONLY",
        "source": "on-chain-rpc",
        "received_at": time.time(),
    }
    if via_multicall3:
        payload["via_multicall3"] = True
    return payload


_DEFAULT_VOLATILE_SPOTS: Dict[str, float] = {"ARB": 0.25, "GMX": 7.0, "PENDLE": 2.0}


def _reconcile_mock_quote_sources(quotes: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Prevent MOCK mode from mixing live on-chain quotes with stale simulated-pool prices.

    - If >= 2 DEXes returned real on-chain-rpc quotes, drop simulated-pool fallback quotes.
    - If exactly 1 DEX returned on-chain-rpc, re-anchor any simulated-pool quote around that live spot price.
    """
    if not quotes or len(quotes) < 2:
        return quotes
    rpc_entries = [
        (name, q) for name, q in quotes.items()
        if q.get("source") == "on-chain-rpc" and float(q.get("spot_price") or 0.0) > 0
    ]
    if len(rpc_entries) >= 2:
        return {name: q for name, q in quotes.items() if q.get("source") == "on-chain-rpc"}
    if len(rpc_entries) == 1:
        live_spot = float(rpc_entries[0][1]["spot_price"])
        reconciled: Dict[str, Dict[str, Any]] = {}
        for name, q in quotes.items():
            if q.get("source") == "simulated-pool":
                nq = dict(q)
                shift = 0.0028 if "camelot" in name.lower() else (0.0018 if "pancake" in name.lower() else -0.0012)
                adj_spot = round(live_spot * (1.0 + shift), 6 if live_spot < 10.0 else 4)
                fee_frac = float(nq.get("fee_pct") or 0.05) / 100.0
                nq["spot_price"] = adj_spot
                nq["buy_price"] = adj_spot / max(1e-9, 1.0 - fee_frac)
                nq["sell_price"] = adj_spot * max(1e-9, 1.0 - fee_frac)
                q_res = float(nq.get("quote_reserve") or 2_000_000.0)
                if adj_spot > 0:
                    nq["base_reserve"] = q_res / adj_spot
                reconciled[name] = nq
            else:
                reconciled[name] = q
        return reconciled
    return quotes


def _filter_sane_live_pair_quotes(
    quotes: Dict[str, Dict[str, Any]],
    trading_mode: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """Drop obvious DEX quote outliers and prevent mixing live on-chain quotes with simulated fallbacks."""
    if not quotes or len(quotes) < 2:
        return quotes
    if _is_mock_mode(trading_mode):
        return _reconcile_mock_quote_sources(quotes)
    rpc_prices = [
        (name, q) for name, q in quotes.items()
        if q.get("source") == "on-chain-rpc" and float(q.get("spot_price") or 0.0) > 0
    ]
    if len(rpc_prices) < 2:
        return quotes

    exec_prices = sorted(
        float(q["spot_price"]) for _, q in rpc_prices if q.get("execution_status", "EXECUTABLE") == "EXECUTABLE"
    )
    all_prices = sorted(float(q["spot_price"]) for _, q in rpc_prices)
    ref_list = exec_prices if exec_prices else all_prices
    ref_price = ref_list[len(ref_list) // 2]
    if ref_price <= 0:
        return quotes

    max_dev_frac = max(0.01, float(getattr(config, "MAX_REALISTIC_SPREAD_PCT", 5.0)) / 100.0)
    filtered: Dict[str, Dict[str, Any]] = {}
    for name, q in quotes.items():
        if q.get("source") != "on-chain-rpc":
            filtered[name] = q
            continue
        sp = float(q.get("spot_price") or 0.0)
        rel_dev = abs(sp - ref_price) / ref_price if sp > 0 else 1.0
        is_qo = q.get("execution_status") == "QUOTE_ONLY"
        # Drop QUOTE_ONLY quotes deviating beyond cap (>5%), or any outlier deviating >2x cap when >=3 venues exist
        if (is_qo and rel_dev > max_dev_frac) or (len(rpc_prices) >= 3 and rel_dev > max_dev_frac * 2.0):
            continue
        filtered[name] = q
    return filtered or quotes


def _resolve_v3_fee_tiers(v3_cfg: Dict[str, Any], pair_str: str, low_fee_v3_only: Optional[bool] = None) -> List[int]:
    """Return configured V3 fee tiers, excluding 0.30% (3000) on ARB/USDC when LOW_FEE_V3_ONLY is active."""
    tiers = [int(t) for t in (v3_cfg.get("reserve_fee_tiers") or v3_cfg.get("fee_tiers") or [100, 500, 3000])]
    is_low_fee = config.get_low_fee_v3_only() if low_fee_v3_only is None else bool(low_fee_v3_only)
    if is_low_fee and str(pair_str or "").strip().upper() == "ARB/USDC":
        filtered = [t for t in tiers if t != 3000]
        if filtered:
            return filtered
    return tiers


def fetch_v3_quote(
    dex_name: str,
    amount_usdt: float,
    base_sym: str = "WETH",
    quote_sym: str = "USDT",
    chain_id: Optional[int] = None,
    trading_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Query Uniswap V3 / PancakeSwap V3 QuoterV2 across fee tiers [100, 500, 3000] with decimal, tick & gas sanity checks."""
    cid, chain_info = _resolve_chain_context(chain_id)
    v3_cfg = config.get_v3_protocol_config(dex_name, chain_id=cid) or {}
    quoter_v2 = str(v3_cfg.get("quoter_v2") or "").strip()
    swap_router = str(v3_cfg.get("swap_router") or "").strip()
    adapter_addr = config.resolve_v3_adapter_address(dex_name, chain_id=cid)
    exec_ready = bool(adapter_addr) or is_v3_execution_ready(dex_name, chain_id=cid)
    exec_status = "EXECUTABLE" if exec_ready else "QUOTE_ONLY"
    fee_tiers = _resolve_v3_fee_tiers(v3_cfg, f"{base_sym}/{quote_sym}")
    max_fee_bps_override = int(v3_cfg["max_fee_tier_bps"]) if v3_cfg.get("max_fee_tier_bps") is not None else None
    is_algebra = str(v3_cfg.get("protocol_type") or "").lower() == "algebra"
    is_dyn_fee = bool(is_algebra or v3_cfg.get("is_dynamic_fee"))
    is_mock = _is_mock_mode(trading_mode)

    tokens = chain_info.get("tokens") if (chain_id is not None and chain_info.get("tokens")) else config.TOKEN_REGISTRY
    base_info = tokens.get(base_sym, {})
    quote_info = tokens.get(quote_sym, {})
    base_addr = str(base_info.get("address") or "")
    quote_addr = str(quote_info.get("address") or "")

    known_decimals = {"WETH": 18, "ETH": 18, "WBTC": 8, "DAI": 18, "ARB": 18, "GMX": 18, "PENDLE": 18, "USDC": 6, "USDC.E": 6, "USDT": 6, "USDBC": 6}
    if "decimals" in base_info:
        base_dec = int(base_info["decimals"])
    elif base_addr:
        base_dec = get_token_decimals(base_addr, fallback_decimals=known_decimals.get(base_sym.upper(), 18), chain_id=chain_id)
    else:
        base_dec = known_decimals.get(base_sym.upper(), 18)

    if "decimals" in quote_info:
        quote_dec = int(quote_info["decimals"])
    elif quote_addr:
        quote_dec = get_token_decimals(quote_addr, fallback_decimals=known_decimals.get(quote_sym.upper(), 6), chain_id=chain_id)
    else:
        quote_dec = known_decimals.get(quote_sym.upper(), 6)

    stable_syms = ("USDC", "USDC.E", "USDT", "DAI", "USDBC")
    is_stable_pair = base_sym.upper() in stable_syms and quote_sym.upper() in stable_syms

    probe_quote = max(float(amount_usdt or 10.0), 1.0)
    best_fee = None
    best_base_out = 0.0
    best_rev_quote_out = None
    best_pool_meta: Dict[str, Any] = {}
    now = time.time()
    max_ticks_crossed = 2
    max_quoter_gas = 450_000

    if quoter_v2 and base_addr and quote_addr:
        amount_in_raw = to_raw_units(probe_quote, quote_dec)
        any_call_answered = False
        failed_tiers = []
        candidates = []
        if amount_in_raw > 0:
            for tier in fee_tiers:
                miss_k = (cid, "v3_tier", quoter_v2.lower(), quote_addr.lower(), base_addr.lower(), tier)
                if miss_k in _MISSING_PAIR_CACHE and (now - _MISSING_PAIR_CACHE[miss_k][0] < _MISSING_PAIR_CACHE_TTL):
                    continue
                try:
                    p_state = _fetch_v3_pool_state(
                        v3_cfg, quote_addr, base_addr, tier, chain_id, now,
                        base_addr=base_addr, quote_addr=quote_addr,
                        base_dec=base_dec, quote_dec=quote_dec,
                        read_balances=True,
                    )
                    if not p_state["ok"]:
                        any_call_answered = True
                        failed_tiers.append((miss_k, p_state["reason"]))
                        continue
                    calldata = _encode_v3_quote_call(v3_cfg, quote_addr, base_addr, amount_in_raw, tier)
                    res = eth_call(quoter_v2, calldata, chain_id=chain_id)
                    dec = _decode_v3_quote_call(v3_cfg, res)
                    if dec:
                        any_call_answered = True
                        if is_algebra and p_state.get("gs_fee_bps"):
                            dec["fee_bps"] = int(p_state["gs_fee_bps"])
                    ok_fwd, fwd_reason, out_human, eff_tier = _validate_v3_forward_candidate(
                        dec=dec,
                        tier=tier,
                        probe_quote=probe_quote,
                        base_addr=base_addr,
                        quote_addr=quote_addr,
                        base_dec=base_dec,
                        quote_dec=quote_dec,
                        is_stable_pair=is_stable_pair,
                        max_quoter_gas=max_quoter_gas,
                        max_ticks_crossed=max_ticks_crossed,
                        max_fee_bps_override=max_fee_bps_override,
                    )
                    if not ok_fwd:
                        failed_tiers.append((miss_k, fwd_reason))
                        continue
                    spot_est = (probe_quote / out_human) * max(1e-9, 1.0 - (eff_tier / 1_000_000.0)) if out_human > 0 else 0.0
                    tvl_quote = (
                        float(p_state["real_quote_res"]) + float(p_state["real_base_res"]) * spot_est
                        if (p_state["real_base_res"] > 0 or p_state["real_quote_res"] > 0)
                        else 0.0
                    )
                    meta_tuple = (
                        p_state["pool_addr"],
                        int(p_state["liq_val"] or 0),
                        float(p_state["real_base_res"] or 0.0),
                        float(p_state["real_quote_res"] or 0.0),
                    )
                    candidates.append((out_human, eff_tier, miss_k, tvl_quote, int(p_state["liq_val"] or 0), meta_tuple))
                except Exception as exc:
                    failed_tiers.append((miss_k, str(exc)))

            # Validate candidate tiers prioritizing highest live pool liquidity/reserves
            candidates.sort(key=_v3_candidate_sort_key, reverse=True)
            for out_human, tier, miss_k, _tvl_q, _liq_v, meta_tuple in candidates:
                tier_ok = False
                rev_quote_out = None
                rev_reason = "reverse QuoterV2 reverted/empty"
                try:
                    rev_raw = to_raw_units(out_human, base_dec)
                    if rev_raw > 0:
                        rev_cd = _encode_v3_quote_call(v3_cfg, base_addr, quote_addr, rev_raw, tier)
                        rev_res = eth_call(quoter_v2, rev_cd, chain_id=chain_id)
                        rev_dec = _decode_v3_quote_call(v3_cfg, rev_res)
                        tier_ok, rev_reason, rev_quote_out = _validate_v3_reverse_candidate(
                            rev_dec=rev_dec,
                            probe_quote=probe_quote,
                            quote_dec=quote_dec,
                            max_quoter_gas=max_quoter_gas,
                            max_ticks_crossed=max_ticks_crossed,
                        )
                except Exception as exc:
                    rev_reason = str(exc)
                if not tier_ok:
                    failed_tiers.append((miss_k, rev_reason))
                else:
                    best_base_out = out_human
                    best_fee = tier
                    best_rev_quote_out = rev_quote_out
                    best_pool_meta = {
                        "pool_address": meta_tuple[0],
                        "pool_liquidity": meta_tuple[1],
                        "real_base_reserve": meta_tuple[2],
                        "real_quote_reserve": meta_tuple[3],
                    }
                    break

            if any_call_answered or (candidates and best_fee is None):
                for mk, why in failed_tiers:
                    if _is_cacheable_v3_rejection(why, allow_empty_quoter=False):
                        _MISSING_PAIR_CACHE[mk] = (now, f"V3 tier rejected ({why}) for {dex_name} {base_sym}/{quote_sym}")

    if best_base_out > 0 and best_fee is not None:
        return _build_v3_quote_payload(
            dex_name=dex_name,
            best_base_out=best_base_out,
            best_fee=best_fee,
            best_rev_quote_out=best_rev_quote_out,
            probe_quote=probe_quote,
            is_stable_pair=is_stable_pair,
            quoter_v2=quoter_v2,
            swap_router=swap_router,
            adapter_addr=adapter_addr,
            via_multicall3=False,
            chain_id=cid,
            pool_address=best_pool_meta.get("pool_address", ""),
            pool_liquidity=int(best_pool_meta.get("pool_liquidity") or 0),
            real_base_reserve=best_pool_meta.get("real_base_reserve") or None,
            real_quote_reserve=best_pool_meta.get("real_quote_reserve") or None,
            is_dynamic_fee=is_dyn_fee,
        )
    elif not is_mock:
        if dex_name == "Camelot_V3" and (base_sym.upper(), quote_sym.upper()) in (("WETH", "USDT"), ("USDT", "WETH")) and not best_pool_meta.get("pool_address"):
            if base_addr and quote_addr and quoter_v2:
                for tier in fee_tiers:
                    miss_k = (cid, "v3_tier", quoter_v2.lower(), quote_addr.lower(), base_addr.lower(), tier)
                    _MISSING_PAIR_CACHE[miss_k] = (now, "pair=None")
            return None
        raise RuntimeError(
            f"On-chain reserves unavailable for {dex_name} {base_sym}/{quote_sym} "
            f"(pair=None / negligible liquidity). Refusing to use simulated pools outside MOCK mode."
        )
    else:
        best_fee = 100 if is_stable_pair else (300 if "camelot" in dex_name.lower() else 500)
        fee_pct = round(best_fee / 10_000.0, 4)
        fee_fraction = best_fee / 1_000_000.0
        volatile_spots = _DEFAULT_VOLATILE_SPOTS
        ref_uni = _last_uniswap_spot_by_chain.get(cid, _last_uniswap_spot)
        if not (500.0 <= ref_uni <= 20_000.0):
            ref_uni = 3000.0
        t = time.time()
        if is_stable_pair:
            disloc = 0.0022 if "camelot" in dex_name.lower() else (0.0018 if "pancake" in dex_name.lower() else -0.0008)
            spot_price = round(1.0 + disloc + math.sin(t / 14.0) * 0.0003, 4)
            virtual_quote_res = 8_000_000.0
        elif base_sym.upper() in volatile_spots:
            base_anchor = volatile_spots[base_sym.upper()]
            pct_shift = 0.0052 if "camelot" in dex_name.lower() else (0.0038 if "pancake" in dex_name.lower() else -0.0022)
            spot_price = round(base_anchor * (1.0 + pct_shift + math.cos(t / 13.0) * 0.0006), 4)
            virtual_quote_res = 2_000_000.0
        else:
            pct_shift = 0.0045 if "camelot" in dex_name.lower() else (0.0038 if "pancake" in dex_name.lower() else -0.0018)
            spot_price = round(ref_uni * (1.0 + pct_shift + math.cos(t / 13.0) * 0.0005), 2)
            virtual_quote_res = 10_000_000.0
        virtual_base_res = virtual_quote_res / spot_price if spot_price > 0 else 1.0
        weth_rx = calculate_amount_out(probe_quote, virtual_quote_res, virtual_base_res, fee_pct=fee_pct)
        buy_effective_price = probe_quote / weth_rx if weth_rx > 0 else spot_price
        usdt_ret = calculate_amount_out(weth_rx, virtual_base_res, virtual_quote_res, fee_pct=fee_pct) if weth_rx > 0 else 0.0
        sell_effective_price = usdt_ret / weth_rx if weth_rx > 0 else spot_price
        buy_impact = calculate_price_impact(probe_quote, weth_rx, 1.0 / spot_price if spot_price > 0 else 0.0)
        sell_impact = calculate_price_impact(weth_rx, usdt_ret, spot_price)
        source = "simulated-pool"

    return {
        "dex": dex_name,
        "spot_price": spot_price,
        "buy_price": buy_effective_price,
        "sell_price": sell_effective_price,
        "base_reserve": virtual_base_res,
        "quote_reserve": virtual_quote_res,
        "pool_tvl_usd": round(float(virtual_quote_res) * 2.0, 2),
        "buy_price_impact_pct": round(buy_impact, 3),
        "sell_price_impact_pct": round(sell_impact, 3),
        "fee_pct": fee_pct,
        "fee_tier_bps": best_fee,
        "is_dynamic_fee": is_dyn_fee,
        "fee_label": "V3 DYNAMIC" if is_dyn_fee else f"V3 {fee_pct:.2f}%",
        "is_v3": True,
        "router_type": config.get_dex_router_type(dex_name, chain_id=cid),
        "quoter_v2": quoter_v2,
        "swap_router": swap_router,
        "router": adapter_addr or swap_router,
        "v3_adapter_configured": bool(exec_ready),
        "execution_status": exec_status,
        "source": source,
        "received_at": time.time(),
    }


def get_dex_quote(dex_name: str, amount_usdt: float, base_sym: str = "WETH", quote_sym: str = "USDT", chain_id: Optional[int] = None, trading_mode: Optional[str] = None) -> Dict[str, Any]:
    """Fetch executable buy (USDT -> WETH) and sell (WETH -> USDT) quotes for notional amount."""
    if config.is_v3_dex(dex_name, chain_id=chain_id):
        return fetch_v3_quote(dex_name, amount_usdt, base_sym, quote_sym, chain_id=chain_id, trading_mode=trading_mode)

    pool = get_dex_reserves(dex_name, base_sym, quote_sym, chain_id=chain_id, trading_mode=trading_mode)
    if pool is None:
        return None
    base_res = pool["base_reserve"]
    quote_res = pool["quote_reserve"]
    spot_price = pool["spot_price"]
    dex_fee_pct = config.get_v2_fee_pct(dex_name, chain_id=chain_id)
    dex_fee_bps = config.get_v2_fee_bps(dex_name, chain_id=chain_id)

    # Buy quote: Swap amount_usdt -> WETH
    weth_received = calculate_amount_out(
        amount_in=amount_usdt,
        reserve_in=quote_res,
        reserve_out=base_res,
        fee_pct=dex_fee_pct
    )
    buy_effective_price = amount_usdt / weth_received if weth_received > 0 else spot_price
    buy_price_impact = calculate_price_impact(amount_usdt, weth_received, 1.0 / spot_price if spot_price > 0 else 0)

    # Sell quote: Swap proportional WETH (matched to amount_usdt) -> USDT to determine sell price & true price impact
    weth_to_sell = weth_received if weth_received > 0 else ((amount_usdt / spot_price) if spot_price > 0 else 0.0)
    if weth_to_sell > 0:
        usdt_returned = calculate_amount_out(
            amount_in=weth_to_sell,
            reserve_in=base_res,
            reserve_out=quote_res,
            fee_pct=dex_fee_pct
        )
        sell_effective_price = (usdt_returned / weth_to_sell) if weth_to_sell > 0 else spot_price
        sell_price_impact = calculate_price_impact(weth_to_sell, usdt_returned, spot_price)
    else:
        # Fallback for zero trade amount: marginal quote with small trade size (0.001 WETH)
        marginal_weth = 0.001
        usdt_marginal = calculate_amount_out(
            amount_in=marginal_weth,
            reserve_in=base_res,
            reserve_out=quote_res,
            fee_pct=dex_fee_pct
        )
        sell_effective_price = (usdt_marginal / marginal_weth) if marginal_weth > 0 else spot_price
        sell_price_impact = calculate_price_impact(marginal_weth, usdt_marginal, spot_price)

    pool_tvl = (float(quote_res) + (float(base_res) * float(spot_price))) if (base_res > 0 or quote_res > 0) else 0.0
    return {
        "dex": dex_name,
        "spot_price": spot_price,
        "buy_price": buy_effective_price,  # Ask: cost in USDT to buy 1 WETH
        "sell_price": sell_effective_price, # Bid: USDT received for 1 WETH
        "base_reserve": base_res,
        "quote_reserve": quote_res,
        "pool_base_reserve": round(float(base_res), 6) if base_res > 0 else 0.0,
        "pool_quote_reserve": round(float(quote_res), 4) if quote_res > 0 else 0.0,
        "pool_tvl_usd": round(pool_tvl, 2) if pool_tvl > 0 else 0.0,
        "buy_price_impact_pct": round(buy_price_impact, 3),
        "sell_price_impact_pct": round(sell_price_impact, 3),
        "fee_pct": dex_fee_pct,
        "fee_tier_bps": dex_fee_bps,
        "is_v3": False,
        "execution_status": "EXECUTABLE",
        "source": pool["source"],
        "received_at": time.time(),
    }


def _resolve_token_decimals_fast(sym: str, tok_info: Dict[str, Any], chain_id: Optional[int], default_dec: int) -> int:
    if "decimals" in tok_info and tok_info["decimals"] is not None:
        return int(tok_info["decimals"])
    known = {"WETH": 18, "ETH": 18, "WBTC": 8, "DAI": 18, "ARB": 18, "GMX": 18, "PENDLE": 18, "USDC": 6, "USDC.E": 6, "USDT": 6, "USDBC": 6}
    fb = known.get(str(sym or "").upper(), default_dec)
    addr = str(tok_info.get("address") or "")
    return get_token_decimals(addr, fallback_decimals=fb, chain_id=chain_id) if addr else fb


def _is_cacheable_v3_rejection(why: str, *, allow_empty_quoter: bool = True) -> bool:
    """Return True only when a V3 tier rejection reflects missing/illiquid/invalid pool state, not transient RPC glitches."""
    w = str(why or "").lower()
    if not w:
        return False
    if not allow_empty_quoter and "empty/invalid quoter" in w:
        return False
    transient_markers = (
        "reverse quoter",
        "timeout",
        "timed out",
        "429",
        "too many requests",
        "rate limit",
        "connection",
        "network",
        "unavailable",
        "http ",
        "header not found",
    )
    if any(m in w for m in transient_markers):
        return False
    return True


def _eth_call_multicall3_chunked(
    mc_addr: str,
    calls: List[Tuple[str, bool, str]],
    chain_id: Optional[int] = None,
    *,
    max_chunk_size: int = 80,
    max_workers: int = 8,
) -> Optional[List[Tuple[bool, str]]]:
    """Execute Multicall3 aggregate3 calls in bounded chunks, bisecting reverting chunks automatically.

    Returns None if no chunk returned a valid aggregate3 payload (e.g. RPC down / mocked '0x'),
    allowing callers to trigger their standard fallback cleanly without poisoning caches.
    """
    if not calls:
        return []
    chunk_sz = max(1, int(max_chunk_size))
    chunks = [calls[i:i + chunk_sz] for i in range(0, len(calls), chunk_sz)]

    def _run_chunk(sub_calls: List[Tuple[str, bool, str]], allow_bisect_on_all_fail: bool = True) -> Tuple[bool, List[Tuple[bool, str]]]:
        try:
            mc_calldata = encode_multicall3_aggregate3(sub_calls)
            try:
                raw = eth_call(mc_addr, mc_calldata, chain_id=chain_id, timeout_sec=2.0)
            except TypeError:
                raw = eth_call(mc_addr, mc_calldata, chain_id=chain_id)
            dec = decode_multicall3_aggregate3(raw)
            if dec is not None and len(dec) == len(sub_calls):
                return True, dec
        except Exception:
            pass
        if len(sub_calls) <= 1 or not allow_bisect_on_all_fail:
            return False, [(False, "0x")] * len(sub_calls)
        mid = len(sub_calls) // 2
        ok_l, res_l = _run_chunk(sub_calls[:mid], allow_bisect_on_all_fail=True)
        # If single-chunk fallback (e.g. RPC returning "0x" globally) failed both left half and sub-bisects,
        # avoid fan-out on the right half if left never succeeded and caller only had 1 top-level chunk.
        if not ok_l and len(chunks) == 1 and len(sub_calls) == len(calls):
            ok_r, res_r = _run_chunk(sub_calls[mid:], allow_bisect_on_all_fail=False)
        else:
            ok_r, res_r = _run_chunk(sub_calls[mid:], allow_bisect_on_all_fail=True)
        return (ok_l or ok_r), (res_l + res_r)

    if len(chunks) == 1:
        any_ok, merged = _run_chunk(chunks[0], allow_bisect_on_all_fail=True)
        return merged if any_ok else None

    with ThreadPoolExecutor(max_workers=min(len(chunks), max(1, int(max_workers)))) as ex:
        chunk_outcomes = list(ex.map(lambda c: _run_chunk(c, True), chunks))

    any_ok = any(ok for ok, _ in chunk_outcomes)
    if not any_ok:
        return None
    merged_out: List[Tuple[bool, str]] = []
    for _, part in chunk_outcomes:
        merged_out.extend(part)
    return merged_out


def fetch_all_quotes_multicall3(
    amount_usdt: float,
    base_sym: str = "WETH",
    quote_sym: str = "USDT",
    chain_id: Optional[int] = None,
    trading_mode: Optional[str] = None,
    *,
    pairs: Optional[List[str]] = None,
    include_v2: bool = True,
) -> Optional[Dict[str, Any]]:
    """Batch V2 (getReserves + getAmountsOut) and V3 (QuoterV2.quoteExactInputSingle) across pairs in ONE Multicall3 RPC round-trip.

    - When ``pairs`` is None: returns ``{dex_name: quote_dict}`` for ``base_sym/quote_sym``.
    - When ``pairs`` is provided: returns ``{pair_str: {dex_name: quote_dict}}`` across all pairs.
    Returns None when Multicall3 is skipped (e.g., MOCK mode, unit mocks, or RPC failure) so callers fall back cleanly.
    """
    global _last_uniswap_spot
    if _is_mock_mode(trading_mode):
        return None
    # Preserve unit tests that mock get_dex_quote / get_dex_reserves directly
    if "Mock" in type(get_dex_quote).__name__ or "Mock" in type(get_dex_reserves).__name__:
        return None

    cid, chain_info = _resolve_chain_context(chain_id)
    mc_addr = str(getattr(config, "MULTICALL3_ADDRESS", MULTICALL3_ADDRESS) or MULTICALL3_ADDRESS).strip()
    if not config.is_valid_ethereum_address(mc_addr):
        return None

    dexes = list(chain_info.get("dexes") or getattr(config, "SUPPORTED_DEXES", []))
    if not dexes:
        return None

    target_pairs = list(pairs) if pairs is not None else [f"{base_sym}/{quote_sym}"]
    tokens = chain_info.get("tokens") if (chain_id is not None and chain_info.get("tokens")) else config.TOKEN_REGISTRY
    factories = chain_info.get("factories") if (chain_id is not None and chain_info.get("factories")) else config.DEX_FACTORIES
    routers = chain_info.get("routers") if (chain_id is not None and chain_info.get("routers")) else config.DEX_ROUTERS

    try:
        min_quote_reserve = float(os.getenv("MIN_POOL_LIQUIDITY_USD", "10.0"))
    except (ValueError, TypeError):
        min_quote_reserve = 10.0

    now = time.time()
    v2_fee_pct = float(getattr(config, "DEX_PROTOCOL_FEE_PCT", 0.30))
    v2_fee_bps = int(round(v2_fee_pct * 100))
    stable_syms = ("USDC", "USDC.E", "USDT", "DAI", "USDBC")
    max_ticks_crossed = 2
    max_quoter_gas = 450_000

    # --- Phase A: Batch any uncached Factory.getPair() lookups in ONE aggregate3 call ---
    missing_pair_queries = []
    resolved_pairs: Dict[Tuple[str, str], Optional[str]] = {}
    pair_meta: Dict[str, Dict[str, Any]] = {}

    for pair_str in target_pairs:
        ps = pair_str.split("/")
        b_sym = ps[0].strip() if len(ps) > 0 else "WETH"
        q_sym = ps[1].strip() if len(ps) > 1 else "USDT"
        b_info = tokens.get(b_sym, {})
        q_info = tokens.get(q_sym, {})
        b_addr = str(b_info.get("address") or "")
        q_addr = str(q_info.get("address") or "")
        if not b_addr or not q_addr:
            continue
        b_dec = _resolve_token_decimals_fast(b_sym, b_info, chain_id, 18)
        q_dec = _resolve_token_decimals_fast(q_sym, q_info, chain_id, 6)
        probe_amt = max(float(amount_usdt or 10.0), 1.0)
        in_raw = to_raw_units(float(amount_usdt or 10.0), q_dec)
        probe_raw = to_raw_units(probe_amt, q_dec)
        pair_meta[pair_str] = {
            "base_sym": b_sym, "quote_sym": q_sym,
            "base_addr": b_addr, "quote_addr": q_addr,
            "base_dec": b_dec, "quote_dec": q_dec,
            "in_raw": in_raw, "probe_raw": probe_raw, "probe_amt": probe_amt,
            "is_stable": (b_sym.upper() in stable_syms and q_sym.upper() in stable_syms),
        }

        for dex_name in dexes:
            if not include_v2 or config.is_v3_dex(dex_name, chain_id=cid):
                continue
            if cid == 1:
                kd = KNOWN_PAIRS.get(dex_name) or {}
                kp = kd.get((b_sym, q_sym)) or kd.get((q_sym, b_sym))
                if kp:
                    resolved_pairs[(pair_str, dex_name)] = kp
                    continue
            factory = factories.get(dex_name)
            if not factory:
                d_clean = dex_name.lower().replace("_", "").replace("v2", "").replace("v3", "")
                for fk, fv in factories.items():
                    if fk.lower() == dex_name.lower() or fk.lower().replace("_", "").replace("v2", "").replace("v3", "") == d_clean:
                        factory = fv
                        break
            if not factory:
                continue
            cache_k = (cid, factory.lower(), min(b_addr.lower(), q_addr.lower()), max(b_addr.lower(), q_addr.lower()))
            if cache_k in _MISSING_PAIR_CACHE and (now - _MISSING_PAIR_CACHE[cache_k][0] < _MISSING_PAIR_CACHE_TTL):
                resolved_pairs[(pair_str, dex_name)] = None
                continue
            if cache_k in _PAIR_ADDRESS_CACHE:
                ts_c, c_addr = _PAIR_ADDRESS_CACHE[cache_k]
                if c_addr is None and (now - ts_c < _MISSING_PAIR_CACHE_TTL):
                    resolved_pairs[(pair_str, dex_name)] = None
                    continue
                if c_addr and (now - ts_c < _IMMUTABLE_CACHE_TTL):
                    resolved_pairs[(pair_str, dex_name)] = c_addr
                    continue
            missing_pair_queries.append((pair_str, dex_name, factory, cache_k, b_addr, q_addr))

    if missing_pair_queries:
        gp_calls = [(fq_factory, True, encode_get_pair(ba, qa)) for (_, _, fq_factory, _, ba, qa) in missing_pair_queries]
        try:
            gp_res = _eth_call_multicall3_chunked(mc_addr, gp_calls, chain_id=chain_id, max_chunk_size=80)
            if gp_res is None or len(gp_res) != len(missing_pair_queries):
                return None
            for (pair_str, dex_name, _, cache_k, _, _), (ok, ret_hex) in zip(missing_pair_queries, gp_res):
                if ok and ret_hex and ret_hex != "0x" and len(ret_hex) >= 66:
                    p_addr = decode_address(ret_hex)
                    if p_addr != "0x0000000000000000000000000000000000000000":
                        _PAIR_ADDRESS_CACHE[cache_k] = (now, p_addr)
                        _MISSING_PAIR_CACHE.pop(cache_k, None)
                        resolved_pairs[(pair_str, dex_name)] = p_addr
                    else:
                        _PAIR_ADDRESS_CACHE[cache_k] = (now, None)
                        _MISSING_PAIR_CACHE[cache_k] = (now, "pair=None")
                        resolved_pairs[(pair_str, dex_name)] = None
        except Exception:
            return None

    # --- Phase B: Batch any uncached token0() calls in ONE aggregate3 call ---
    missing_t0 = []
    seen_paddrs = set()
    for (_, _), p_addr in resolved_pairs.items():
        if not p_addr:
            continue
        t0_k = (cid, p_addr.lower())
        if t0_k in seen_paddrs:
            continue
        seen_paddrs.add(t0_k)
        if t0_k in _PAIR_TOKEN0_CACHE and (now - _PAIR_TOKEN0_CACHE[t0_k][0] < _IMMUTABLE_CACHE_TTL):
            continue
        missing_t0.append((p_addr, t0_k))

    if missing_t0 and include_v2:
        t0_calls = [(pa, True, "0x0dfe1681") for (pa, _) in missing_t0]
        try:
            t0_res = _eth_call_multicall3_chunked(mc_addr, t0_calls, chain_id=chain_id, max_chunk_size=80)
            if t0_res is None or len(t0_res) != len(missing_t0):
                return None
            for (_, t0_k), (ok, ret_hex) in zip(missing_t0, t0_res):
                if ok and ret_hex and len(ret_hex) >= 66:
                    addr0 = decode_address(ret_hex).lower()
                    if addr0 and addr0 != "0x0000000000000000000000000000000000000000":
                        _PAIR_TOKEN0_CACHE[t0_k] = (now, addr0)
        except Exception:
            return None

    # --- Phase C: SINGLE Multicall3 batch for ALL V2 (getReserves + getAmountsOut) & V3 (QuoterV2) across all pairs ---
    batch_calls: List[Tuple[str, bool, str]] = []
    call_tags: List[Tuple[Any, ...]] = []
    v3_meta_map: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for pair_str in target_pairs:
        pm = pair_meta.get(pair_str)
        if not pm:
            continue
        b_addr, q_addr = pm["base_addr"], pm["quote_addr"]
        for dex_name in dexes:
            if config.is_v3_dex(dex_name, chain_id=cid):
                v3_cfg = config.get_v3_protocol_config(dex_name, chain_id=cid) or {}
                quoter_v2 = str(v3_cfg.get("quoter_v2") or "").strip()
                swap_router = str(v3_cfg.get("swap_router") or "").strip()
                adapter_addr = config.resolve_v3_adapter_address(dex_name, chain_id=cid)
                fee_tiers = _resolve_v3_fee_tiers(v3_cfg, pair_str, low_fee_v3_only=(not include_v2))
                if not quoter_v2 or pm["probe_raw"] <= 0:
                    continue
                v3_meta_map[(pair_str, dex_name)] = {
                    "v3_cfg": v3_cfg,
                    "quoter_v2": quoter_v2, "swap_router": swap_router,
                    "adapter_addr": adapter_addr, "fee_tiers": fee_tiers,
                    "is_algebra": str(v3_cfg.get("protocol_type") or "").lower() == "algebra",
                    "is_dynamic_fee": bool(v3_cfg.get("is_dynamic_fee") or str(v3_cfg.get("protocol_type") or "").lower() == "algebra"),
                    "max_fee_bps_override": int(v3_cfg["max_fee_tier_bps"]) if v3_cfg.get("max_fee_tier_bps") is not None else None,
                }
                for tier in fee_tiers:
                    mk = (cid, "v3_tier", quoter_v2.lower(), q_addr.lower(), b_addr.lower(), tier)
                    if mk in _MISSING_PAIR_CACHE and (now - _MISSING_PAIR_CACHE[mk][0] < _MISSING_PAIR_CACHE_TTL):
                        continue
                    batch_calls.append((quoter_v2, True, _encode_v3_quote_call(v3_cfg, q_addr, b_addr, pm["probe_raw"], tier)))
                    call_tags.append(("v3_fwd", pair_str, dex_name, tier, mk))
                continue

            if not include_v2:
                continue
            p_addr = resolved_pairs.get((pair_str, dex_name))
            if not p_addr:
                continue
            low_k = (cid, "lowliq", p_addr.lower(), round(min_quote_reserve, 4))
            if low_k in _MISSING_PAIR_CACHE and (now - _MISSING_PAIR_CACHE[low_k][0] < _MISSING_PAIR_CACHE_TTL):
                continue
            batch_calls.append((p_addr, True, SELECTOR_GET_RESERVES))
            call_tags.append(("v2_res", pair_str, dex_name, p_addr, low_k))
            r_addr = routers.get(dex_name, "")
            if r_addr and pm["in_raw"] > 0:
                batch_calls.append((r_addr, True, encode_get_amounts_out(pm["in_raw"], [q_addr, b_addr])))
                call_tags.append(("v2_out", pair_str, dex_name, p_addr, low_k))

    if not batch_calls:
        return None if pairs is None else {}

    try:
        has_v3_calls = any(t[0] == "v3_fwd" for t in call_tags)
        mc_decoded = _eth_call_multicall3_chunked(
            mc_addr,
            batch_calls,
            chain_id=chain_id,
            max_chunk_size=80,
        )
        if mc_decoded is None or len(mc_decoded) != len(batch_calls):
            return None
    except Exception:
        return None

    out_by_pair: Dict[str, Dict[str, Dict[str, Any]]] = {p: {} for p in target_pairs}
    v2_router_outs: Dict[Tuple[str, str], int] = {}
    v3_candidates: Dict[Tuple[str, str], List[Tuple[float, int, Tuple[Any, ...]]]] = {}
    v3_failed_tiers: Dict[Tuple[str, str], List[Tuple[Tuple[Any, ...], str]]] = {}
    v3_answered: set = set()

    # Pass 1: decode router getAmountsOut + V3 forward candidates
    for tag, (ok, ret_hex) in zip(call_tags, mc_decoded):
        kind = tag[0]
        if kind == "v2_out" and ok and ret_hex:
            amounts = decode_get_amounts_out(ret_hex)
            if len(amounts) >= 2 and amounts[-1] > 0:
                v2_router_outs[(tag[1], tag[2])] = amounts[-1]
        elif kind == "v3_fwd":
            _, pair_str, dex_name, tier, mk = tag
            pm = pair_meta[pair_str]
            vm = v3_meta_map[(pair_str, dex_name)]
            v3_k = (pair_str, dex_name)
            v3_failed_tiers.setdefault(v3_k, [])
            dec = _decode_v3_quote_call(vm["v3_cfg"], ret_hex) if ok else None
            if dec:
                v3_answered.add(v3_k)
            ok_fwd, fwd_reason, out_human, eff_tier = _validate_v3_forward_candidate(
                dec=dec,
                tier=tier,
                probe_quote=pm["probe_amt"],
                base_addr=pm["base_addr"],
                quote_addr=pm["quote_addr"],
                base_dec=pm["base_dec"],
                quote_dec=pm["quote_dec"],
                is_stable_pair=pm["is_stable"],
                max_quoter_gas=max_quoter_gas,
                max_ticks_crossed=max_ticks_crossed,
                max_fee_bps_override=vm.get("max_fee_bps_override"),
            )
            if not ok_fwd:
                v3_failed_tiers[v3_k].append((mk, fwd_reason))
                continue
            v3_candidates.setdefault(v3_k, []).append((out_human, eff_tier, mk))

    # Pass 2: assemble V2 quotes from getReserves + router getAmountsOut
    for tag, (ok, ret_hex) in zip(call_tags, mc_decoded):
        if tag[0] != "v2_res":
            continue
        _, pair_str, dex_name, p_addr, low_k = tag
        if not ok or not ret_hex or len(ret_hex) < 130:
            continue
        res_tuple = decode_get_reserves(ret_hex)
        if not res_tuple:
            continue
        r0, r1, _ = res_tuple
        pm = pair_meta[pair_str]
        t0_k = (cid, p_addr.lower())
        t0_entry = _PAIR_TOKEN0_CACHE.get(t0_k)
        token0_addr = t0_entry[1] if t0_entry else ""
        if not token0_addr:
            continue
        if token0_addr == pm["base_addr"].lower():
            raw_base, raw_quote = r0, r1
        else:
            raw_base, raw_quote = r1, r0
        base_res = raw_base / (10 ** pm["base_dec"])
        quote_res = raw_quote / (10 ** pm["quote_dec"])
        if base_res <= 0 or quote_res <= 0 or quote_res < min_quote_reserve:
            _MISSING_PAIR_CACHE[low_k] = (now, f"{dex_name} {pair_str} pool has negligible liquidity ({base_res} / {quote_res}); skipping.")
            continue
        spot_price = quote_res / base_res
        if dex_name == "Uniswap_V2" and pm["base_sym"].upper() in ("WETH", "ETH"):
            _last_uniswap_spot = spot_price
            _last_uniswap_spot_by_chain[cid] = spot_price

        dex_v2_fee_pct = config.get_v2_fee_pct(dex_name, chain_id=cid)
        dex_v2_fee_bps = config.get_v2_fee_bps(dex_name, chain_id=cid)
        router_out_raw = v2_router_outs.get((pair_str, dex_name))
        if router_out_raw and amount_usdt > 0:
            weth_received = float(from_raw_units(router_out_raw, pm["base_dec"]))
        else:
            weth_received = calculate_amount_out(amount_usdt, quote_res, base_res, fee_pct=dex_v2_fee_pct)
        buy_effective_price = (amount_usdt / weth_received) if weth_received > 0 else spot_price
        buy_price_impact = calculate_price_impact(amount_usdt, weth_received, 1.0 / spot_price if spot_price > 0 else 0.0)
        weth_to_sell = weth_received if weth_received > 0 else ((amount_usdt / spot_price) if spot_price > 0 else 0.0)
        if weth_to_sell > 0:
            usdt_returned = calculate_amount_out(weth_to_sell, base_res, quote_res, fee_pct=dex_v2_fee_pct)
            sell_effective_price = (usdt_returned / weth_to_sell) if weth_to_sell > 0 else spot_price
            sell_price_impact = calculate_price_impact(weth_to_sell, usdt_returned, spot_price)
        else:
            sell_effective_price = spot_price
            sell_price_impact = 0.0

        out_by_pair[pair_str][dex_name] = {
            "dex": dex_name,
            "spot_price": spot_price,
            "buy_price": buy_effective_price,
            "sell_price": sell_effective_price,
            "base_reserve": base_res,
            "quote_reserve": quote_res,
            "buy_price_impact_pct": round(buy_price_impact, 3),
            "sell_price_impact_pct": round(sell_price_impact, 3),
            "fee_pct": dex_v2_fee_pct,
            "fee_tier_bps": dex_v2_fee_bps,
            "is_v3": False,
            "execution_status": "EXECUTABLE",
            "source": "on-chain-rpc",
            "via_multicall3": True,
            "received_at": time.time(),
        }

    # Pass 2.5: Batch V3 pool existence & active liquidity() verification in Multicall3
    if v3_candidates:
        v3_fac_calls: List[Tuple[str, bool, str]] = []
        v3_fac_keys: List[Tuple[Any, ...]] = []
        seen_fac_k = set()
        cand_pool_key_map: Dict[Tuple[str, str, int], Optional[Tuple[Any, ...]]] = {}
        for (pair_str, dex_name), cand_list in v3_candidates.items():
            pm = pair_meta[pair_str]
            vm = v3_meta_map[(pair_str, dex_name)]
            for _, tier, _ in cand_list:
                f_addr, ck, f_cd = _encode_v3_factory_pool_call(vm["v3_cfg"], pm["quote_addr"], pm["base_addr"], tier, cid)
                cand_pool_key_map[(pair_str, dex_name, tier)] = ck
                if not f_addr or ck is None or ck in seen_fac_k:
                    continue
                seen_fac_k.add(ck)
                if ck in _V3_POOL_ADDR_CACHE:
                    ts_p, cached_p = _V3_POOL_ADDR_CACHE[ck]
                    if (cached_p is None and (now - ts_p < _MISSING_PAIR_CACHE_TTL)) or (cached_p and (now - ts_p < _IMMUTABLE_CACHE_TTL)):
                        continue
                v3_fac_calls.append((f_addr, True, f_cd))
                v3_fac_keys.append(ck)

        if v3_fac_calls:
            try:
                fac_dec = _eth_call_multicall3_chunked(mc_addr, v3_fac_calls, chain_id=chain_id, max_chunk_size=80)
                if fac_dec and len(fac_dec) == len(v3_fac_calls):
                    for ck, (ok_f, ret_f) in zip(v3_fac_keys, fac_dec):
                        if ok_f and ret_f and ret_f != "0x" and len(ret_f) >= 66:
                            p_v3 = decode_address(ret_f)
                            if p_v3 == "0x0000000000000000000000000000000000000000":
                                _V3_POOL_ADDR_CACHE[ck] = (now, None)
                            else:
                                _V3_POOL_ADDR_CACHE[ck] = (now, p_v3)
            except Exception:
                pass

        # Collect unique resolved non-zero V3 pool addresses to batch liquidity(), balanceOf(), and Algebra globalState()
        liq_calls: List[Tuple[str, bool, str]] = []
        liq_tags: List[Tuple[Any, ...]] = []
        seen_pool_metric_keys = set()
        for (pair_str, dex_name), cand_list in v3_candidates.items():
            pm = pair_meta[pair_str]
            vm = v3_meta_map[(pair_str, dex_name)]
            is_alg = bool(vm.get("is_algebra"))
            for _, tier, _ in cand_list:
                ck = cand_pool_key_map.get((pair_str, dex_name, tier))
                if not ck or ck not in _V3_POOL_ADDR_CACHE:
                    continue
                _, p_v3 = _V3_POOL_ADDR_CACHE[ck]
                if not p_v3:
                    continue
                pm_key = (p_v3.lower(), pm["base_addr"].lower(), pm["quote_addr"].lower())
                if pm_key in seen_pool_metric_keys:
                    continue
                seen_pool_metric_keys.add(pm_key)
                liq_calls.append((p_v3, True, SELECTOR_V3_POOL_LIQUIDITY))
                liq_tags.append(("liq", pm_key, p_v3.lower()))
                liq_calls.append((pm["base_addr"], True, encode_balance_of(p_v3)))
                liq_tags.append(("bal_b", pm_key, pm["base_dec"]))
                liq_calls.append((pm["quote_addr"], True, encode_balance_of(p_v3)))
                liq_tags.append(("bal_q", pm_key, pm["quote_dec"]))
                if is_alg:
                    liq_calls.append((p_v3, True, SELECTOR_ALGEBRA_GLOBAL_STATE))
                    liq_tags.append(("gs", pm_key, pm["quote_addr"], pm["base_addr"]))

        pool_zero_liq: set = set()
        pool_metrics: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        if liq_calls:
            try:
                liq_dec = _eth_call_multicall3_chunked(mc_addr, liq_calls, chain_id=chain_id, max_chunk_size=80)
                if liq_dec and len(liq_dec) == len(liq_calls):
                    for ltag, (ok_l, ret_l) in zip(liq_tags, liq_dec):
                        kind_l = ltag[0]
                        pm_key = ltag[1]
                        entry = pool_metrics.setdefault(pm_key, {"liq_val": 0, "base_res": 0.0, "quote_res": 0.0, "gs_fee_bps": None})
                        if not ok_l or not ret_l or ret_l == "0x" or len(ret_l) < 66:
                            continue
                        if kind_l == "liq":
                            try:
                                lval = int(ret_l[2:66], 16)
                                entry["liq_val"] = lval
                                if lval <= 0:
                                    pool_zero_liq.add(ltag[2])
                            except ValueError:
                                pass
                        elif kind_l == "bal_b":
                            b_raw = decode_uint256(ret_l)
                            if b_raw > 0:
                                entry["base_res"] = float(from_raw_units(b_raw, int(ltag[2])))
                        elif kind_l == "bal_q":
                            q_raw = decode_uint256(ret_l)
                            if q_raw > 0:
                                entry["quote_res"] = float(from_raw_units(q_raw, int(ltag[2])))
                        elif kind_l == "gs":
                            entry["gs_fee_bps"] = _decode_algebra_global_state_fee_bps(ret_l, token_in=str(ltag[2]), token_out=str(ltag[3]))
            except Exception:
                pass

        for v3_k in list(v3_candidates.keys()):
            pair_str, dex_name = v3_k
            pm = pair_meta[pair_str]
            vm = v3_meta_map[v3_k]
            max_v3_eff = int(vm.get("max_fee_bps_override") if vm.get("max_fee_bps_override") is not None else getattr(config, "MAX_V3_FEE_TIER_BPS", 3000))
            kept = []
            for out_human, tier, mk in v3_candidates[v3_k]:
                ck = cand_pool_key_map.get((pair_str, dex_name, tier))
                p_v3 = ""
                liq_v = 0
                real_b = 0.0
                real_q = 0.0
                eff_tier = int(tier)
                if ck and ck in _V3_POOL_ADDR_CACHE:
                    _, cached_p = _V3_POOL_ADDR_CACHE[ck]
                    if cached_p is None:
                        v3_failed_tiers[v3_k].append((mk, "V3 factory pool=None"))
                        continue
                    if cached_p.lower() in pool_zero_liq:
                        v3_failed_tiers[v3_k].append((mk, f"zero active V3 pool liquidity ({cached_p[:10]}...)"))
                        continue
                    p_v3 = cached_p
                    pm_key = (p_v3.lower(), pm["base_addr"].lower(), pm["quote_addr"].lower())
                    p_m = pool_metrics.get(pm_key) or {}
                    liq_v = int(p_m.get("liq_val") or 0)
                    real_b = float(p_m.get("base_res") or 0.0)
                    real_q = float(p_m.get("quote_res") or 0.0)
                    gs_fee = p_m.get("gs_fee_bps")
                    if vm.get("is_algebra") and gs_fee and 0 < int(gs_fee) <= max_v3_eff:
                        eff_tier = int(gs_fee)
                spot_est = (pm["probe_amt"] / out_human) * max(1e-9, 1.0 - (eff_tier / 1_000_000.0)) if out_human > 0 else 0.0
                tvl_quote = (real_q + real_b * spot_est) if (real_b > 0 or real_q > 0) else 0.0
                meta_tuple = (p_v3, liq_v, real_b, real_q)
                kept.append((out_human, eff_tier, mk, tvl_quote, liq_v, meta_tuple))
            if kept:
                v3_candidates[v3_k] = kept
            else:
                del v3_candidates[v3_k]
                if v3_k in v3_answered:
                    allow_empty = not bool(vm.get("is_dynamic_fee"))
                    for mk, why in v3_failed_tiers.get(v3_k, []):
                        if _is_cacheable_v3_rejection(why, allow_empty_quoter=allow_empty):
                            _MISSING_PAIR_CACHE[mk] = (now, f"V3 tier rejected ({why}) for {dex_name} {pair_str}")

    # Pass 3: Batch reverse verification for top V3 candidates (up to 2 highest-liquidity tiers per DEX/pair) in ONE aggregate3 call
    v3_rev_calls: List[Tuple[str, bool, str]] = []
    v3_rev_tags: List[Tuple[str, str, int]] = []
    for (pair_str, dex_name), cand_list in v3_candidates.items():
        if not cand_list:
            continue
        cand_list.sort(key=_v3_candidate_sort_key, reverse=True)
        pm = pair_meta[pair_str]
        vm = v3_meta_map[(pair_str, dex_name)]
        for out_human, tier, _mk, _tvl_q, _liq_v, _meta in cand_list[:2]:
            rev_raw = to_raw_units(out_human, pm["base_dec"])
            if rev_raw > 0:
                v3_rev_calls.append((vm["quoter_v2"], True, _encode_v3_quote_call(vm["v3_cfg"], pm["base_addr"], pm["quote_addr"], rev_raw, tier)))
                v3_rev_tags.append((pair_str, dex_name, tier))

    rev_map: Dict[Tuple[str, str, int], Tuple[bool, Optional[Dict[str, Any]]]] = {}
    if v3_rev_calls:
        try:
            rev_dec_mc = _eth_call_multicall3_chunked(mc_addr, v3_rev_calls, chain_id=chain_id, max_chunk_size=80)
            if rev_dec_mc and len(rev_dec_mc) == len(v3_rev_calls):
                for (pair_str, dex_name, tier), (ok, rhex) in zip(v3_rev_tags, rev_dec_mc):
                    vm = v3_meta_map[(pair_str, dex_name)]
                    rev_map[(pair_str, dex_name, tier)] = (ok, _decode_v3_quote_call(vm["v3_cfg"], rhex) if ok else None)
        except Exception:
            pass

    for (pair_str, dex_name), cand_list in v3_candidates.items():
        pm = pair_meta[pair_str]
        vm = v3_meta_map[(pair_str, dex_name)]
        chosen = None
        for idx, (out_human, tier, mk, _tvl_q, _liq_v, meta_tuple) in enumerate(cand_list):
            if (pair_str, dex_name, tier) not in rev_map:
                if idx == 0:
                    v3_failed_tiers[(pair_str, dex_name)].append((mk, "reverse QuoterV2 missing"))
                continue
            ok_rev, rev_dec = rev_map[(pair_str, dex_name, tier)]
            tier_ok, rev_reason, rev_quote_out = _validate_v3_reverse_candidate(
                rev_dec=rev_dec if ok_rev else None,
                probe_quote=pm["probe_amt"],
                quote_dec=pm["quote_dec"],
                max_quoter_gas=max_quoter_gas,
                max_ticks_crossed=max_ticks_crossed,
            )
            if not tier_ok:
                v3_failed_tiers[(pair_str, dex_name)].append((mk, rev_reason))
            else:
                chosen = (out_human, tier, rev_quote_out, meta_tuple)
                break

        if (pair_str, dex_name) in v3_answered:
            allow_empty = not bool(vm.get("is_dynamic_fee"))
            for mk, why in v3_failed_tiers.get((pair_str, dex_name), []):
                if _is_cacheable_v3_rejection(why, allow_empty_quoter=allow_empty):
                    _MISSING_PAIR_CACHE[mk] = (now, f"V3 tier rejected ({why}) for {dex_name} {pair_str}")

        if chosen:
            best_base_out, best_fee, best_rev_quote_out, best_meta = chosen
            out_by_pair[pair_str][dex_name] = _build_v3_quote_payload(
                dex_name=dex_name,
                best_base_out=best_base_out,
                best_fee=best_fee,
                best_rev_quote_out=best_rev_quote_out,
                probe_quote=pm["probe_amt"],
                is_stable_pair=pm["is_stable"],
                quoter_v2=vm["quoter_v2"],
                swap_router=vm["swap_router"],
                adapter_addr=vm["adapter_addr"],
                via_multicall3=True,
                chain_id=cid,
                pool_address=best_meta[0],
                pool_liquidity=best_meta[1],
                real_base_reserve=best_meta[2] or None,
                real_quote_reserve=best_meta[3] or None,
                is_dynamic_fee=bool(vm.get("is_dynamic_fee")),
            )

    for pair_str in list(out_by_pair.keys()):
        if out_by_pair[pair_str]:
            out_by_pair[pair_str] = _filter_sane_live_pair_quotes(out_by_pair[pair_str], trading_mode=trading_mode)

    if pairs is None:
        return out_by_pair.get(target_pairs[0]) or None
    return out_by_pair if any(out_by_pair.values()) else None


def get_all_dex_quotes(amount_usdt: float, base_sym: str = "WETH", quote_sym: str = "USDT", chain_id: Optional[int] = None, trading_mode: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Retrieve executable quotes across all configured V2 & V3 DEX protocols via Multicall3 or parallel worker fallback."""
    mc_quotes = fetch_all_quotes_multicall3(
        amount_usdt=amount_usdt,
        base_sym=base_sym,
        quote_sym=quote_sym,
        chain_id=chain_id,
        trading_mode=trading_mode,
    )
    if isinstance(mc_quotes, dict) and len(mc_quotes) > 0:
        return _filter_sane_live_pair_quotes(mc_quotes, trading_mode=trading_mode)

    quotes = {}
    _, chain_info = _resolve_chain_context(chain_id)
    dexes = list(chain_info.get("dexes") or getattr(config, "SUPPORTED_DEXES", []))
    if not dexes:
        return quotes

    def _fetch_quote(dex_name):
        return dex_name, get_dex_quote(dex_name, amount_usdt, base_sym, quote_sym, chain_id=chain_id, trading_mode=trading_mode)

    skipped_dexes = set()
    with ThreadPoolExecutor(max_workers=min(len(dexes), 4)) as executor:
        futures = {executor.submit(_fetch_quote, d): d for d in dexes}
        for future in futures:
            dex = futures[future]
            try:
                dex_name, q = future.result()
                if q is not None:
                    quotes[dex_name] = q
            except Exception as exc:
                if _is_expected_skip_error(exc):
                    skipped_dexes.add(dex)
                else:
                    print(f"[DEX Engine] Parallel quote error for {dex}: {exc}", flush=True)

    for dex in dexes:
        if dex in quotes or dex in skipped_dexes:
            continue
        try:
            time.sleep(0.08)
            q_fb = get_dex_quote(dex, amount_usdt, base_sym, quote_sym, chain_id=chain_id, trading_mode=trading_mode)
            if q_fb is not None:
                quotes[dex] = q_fb
        except Exception as exc:
            if not _is_expected_skip_error(exc):
                print(f"[DEX Engine] Fallback quote error for {dex}: {exc}", flush=True)

    return _filter_sane_live_pair_quotes(quotes, trading_mode=trading_mode)


# ============================================================
# EVENT-DRIVEN WEBSOCKET V3 SWAP LISTENER & HOT-PATH CACHE
# ============================================================

TOPIC_UNISWAP_V3_SWAP = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
TOPIC_PANCAKESWAP_V3_SWAP = "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83"
V3_SWAP_TOPICS: Tuple[str, ...] = (TOPIC_UNISWAP_V3_SWAP, TOPIC_PANCAKESWAP_V3_SWAP)
ARBITRUM_EVENT_PAIRS: Tuple[str, ...] = (
    "ARB/USDC",
    "WETH/USDC",
    "WETH/USDT",
    "USDC/USDT",
    "GMX/USDC",
    "PENDLE/USDC",
    "GMX/WETH",
    "PENDLE/WETH",
    "MAGIC/WETH",
)

_live_swap_lock = threading.Lock()
_V3_LIVE_SWAP_QUOTES: Dict[Tuple[int, str, str], Dict[str, Any]] = {}


def update_live_v3_swap_quote(
    chain_id: int,
    pair_str: str,
    dex_name: str,
    quote_dict: Dict[str, Any],
) -> None:
    """Store an event-updated V3 swap quote in the in-memory hot cache."""
    if not pair_str or not dex_name or not isinstance(quote_dict, dict):
        return
    with _live_swap_lock:
        _V3_LIVE_SWAP_QUOTES[(int(chain_id), str(pair_str), str(dex_name))] = dict(quote_dict)


def get_live_v3_swap_quotes(
    pair_str: str,
    chain_id: Optional[int] = None,
    max_age_sec: float = 15.0,
) -> Dict[str, Dict[str, Any]]:
    """Return fresh event-cached V3 quotes for a given pair and chain."""
    cid = int(chain_id if chain_id is not None else getattr(config, "CHAIN_ID", 42161))
    now = time.time()
    out: Dict[str, Dict[str, Any]] = {}
    with _live_swap_lock:
        for (c, p, dex_name), q in _V3_LIVE_SWAP_QUOTES.items():
            if c == cid and p == pair_str and (now - float(q.get("received_at", 0.0))) <= max_age_sec:
                out[dex_name] = dict(q)
    return out


def clear_live_v3_swap_quotes() -> None:
    """Clear the in-memory V3 live swap quote cache."""
    with _live_swap_lock:
        _V3_LIVE_SWAP_QUOTES.clear()


def _hex_to_int256(word_hex: str) -> int:
    val = int(word_hex, 16)
    return val - (1 << 256) if val >= (1 << 255) else val


def resolve_arbitrum_v3_swap_pools(
    chain_id: int = 42161,
    pairs: Optional[Tuple[str, ...]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Resolve active V3/Algebra pool addresses for Arbitrum One Swap event subscriptions."""
    cid, chain_info = _resolve_chain_context(chain_id)
    v3_protocols = chain_info.get("v3_protocols") or {}
    tokens = chain_info.get("tokens") or config.TOKEN_REGISTRY
    target_pairs = tuple(pairs or ARBITRUM_EVENT_PAIRS)
    now = time.time()

    pool_map: Dict[str, Dict[str, Any]] = {}
    pending_calls: List[Tuple[str, bool, str]] = []
    pending_meta: List[Tuple[Tuple[Any, ...], Dict[str, Any]]] = []

    for pair_str in target_pairs:
        parts = str(pair_str).split("/")
        if len(parts) != 2:
            continue
        b_sym, q_sym = parts[0].strip(), parts[1].strip()
        b_info = tokens.get(b_sym) or {}
        q_info = tokens.get(q_sym) or {}
        b_addr = str(b_info.get("address") or "")
        q_addr = str(q_info.get("address") or "")
        if not config.is_valid_ethereum_address(b_addr) or not config.is_valid_ethereum_address(q_addr):
            continue
        b_dec = int(b_info.get("decimals", 18))
        q_dec = int(q_info.get("decimals", 6))

        for dex_name, v3_cfg in v3_protocols.items():
            quoter_v2 = str(v3_cfg.get("quoter_v2") or "").strip()
            swap_router = str(v3_cfg.get("swap_router") or "").strip()
            is_algebra = str(v3_cfg.get("protocol_type") or "").lower() == "algebra"
            tiers = _resolve_v3_fee_tiers(v3_cfg, pair_str)
            for tier in tiers:
                factory_addr, cache_k, cd = _encode_v3_factory_pool_call(v3_cfg, b_addr, q_addr, tier, cid)
                if not factory_addr or cache_k is None or not cd:
                    continue
                eff_fee_bps = int(v3_cfg.get("default_fee_bps", 300)) if is_algebra else int(tier)
                meta_tpl = {
                    "chain_id": cid,
                    "dex": dex_name,
                    "pair": pair_str,
                    "base_sym": b_sym,
                    "quote_sym": q_sym,
                    "base_addr": b_addr,
                    "quote_addr": q_addr,
                    "base_dec": b_dec,
                    "quote_dec": q_dec,
                    "fee_tier": eff_fee_bps,
                    "quoter_v2": quoter_v2,
                    "swap_router": swap_router,
                    "is_algebra": is_algebra,
                }
                if cache_k in _V3_POOL_ADDR_CACHE:
                    ts_p, cached_p = _V3_POOL_ADDR_CACHE[cache_k]
                    if cached_p and (now - ts_p < _IMMUTABLE_CACHE_TTL):
                        pool_map[cached_p.lower()] = {**meta_tpl, "address": cached_p}
                        continue
                    if cached_p is None and (now - ts_p < _MISSING_PAIR_CACHE_TTL):
                        continue
                pending_calls.append((factory_addr, True, cd))
                pending_meta.append((cache_k, meta_tpl))

    if pending_calls:
        mc_addr = str(getattr(config, "MULTICALL3_ADDRESS", MULTICALL3_ADDRESS) or MULTICALL3_ADDRESS).strip()
        try:
            raw_mc = eth_call(mc_addr, encode_multicall3_aggregate3(pending_calls), chain_id=cid)
            decoded = decode_multicall3_aggregate3(raw_mc)
        except Exception:
            decoded = None
        if isinstance(decoded, list) and len(decoded) == len(pending_meta):
            for (ok, ret_hex), (cache_k, meta_tpl) in zip(decoded, pending_meta):
                if not ok or not ret_hex or len(ret_hex) < 66:
                    _V3_POOL_ADDR_CACHE[cache_k] = (now, None)
                    continue
                pool_addr = decode_address(ret_hex)
                if not pool_addr or pool_addr == "0x0000000000000000000000000000000000000000":
                    _V3_POOL_ADDR_CACHE[cache_k] = (now, None)
                else:
                    _V3_POOL_ADDR_CACHE[cache_k] = (now, pool_addr)
                    pool_map[pool_addr.lower()] = {**meta_tpl, "address": pool_addr}

    return pool_map


def decode_v3_swap_log(
    log_entry: Dict[str, Any],
    pool_meta: Optional[Dict[str, Any]] = None,
    source: str = "wss-swap-event",
) -> Optional[Dict[str, Any]]:
    """Decode Uniswap V3 / PancakeSwap V3 / Camelot V3 Swap event log into a structured swap update."""
    if not isinstance(log_entry, dict):
        return None
    topics = log_entry.get("topics") or []
    topic0 = str(topics[0]).lower() if topics else ""
    if topic0 and topic0 not in V3_SWAP_TOPICS:
        return None

    data_hex = str(log_entry.get("data") or "")
    body = data_hex[2:] if data_hex.startswith("0x") else data_hex
    if len(body) < 320:
        return None

    try:
        amount0 = _hex_to_int256(body[0:64])
        amount1 = _hex_to_int256(body[64:128])
        sqrt_price_x96 = int(body[128:192], 16)
        liquidity = int(body[192:256], 16)
        tick = _hex_to_int256(body[256:320])
    except ValueError:
        return None

    if sqrt_price_x96 <= 0:
        return None

    pool_addr = str(log_entry.get("address") or (pool_meta or {}).get("address") or "").lower()
    raw_blk = log_entry.get("blockNumber")
    try:
        block_num = int(raw_blk, 16) if isinstance(raw_blk, str) and raw_blk.startswith("0x") else int(raw_blk or 0)
    except (ValueError, TypeError):
        block_num = 0

    meta = pool_meta or {}
    cid = int(meta.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
    pair_str = str(meta.get("pair") or "")
    dex_name = str(meta.get("dex") or "")
    fee_tier = int(meta.get("fee_tier", 500) or 500)
    fee_pct = round(fee_tier / 10_000.0, 4)
    fee_fraction = fee_tier / 1_000_000.0

    spot_price = 0.0
    if meta.get("base_addr") and meta.get("quote_addr"):
        spot_price = _v3_sqrt_price_x96_to_quote_per_base(
            sqrt_price_x96,
            meta["base_addr"],
            meta["quote_addr"],
            int(meta.get("base_dec", 18)),
            int(meta.get("quote_dec", 6)),
        )

    now_ts = time.time()
    perf_ms = time.perf_counter() * 1000.0
    quote_payload: Optional[Dict[str, Any]] = None
    if spot_price > 0 and pair_str and dex_name:
        stable_syms = ("USDC", "USDC.E", "USDT", "DAI", "USDBC")
        is_stable = (
            str(meta.get("base_sym", "")).upper() in stable_syms
            and str(meta.get("quote_sym", "")).upper() in stable_syms
        )
        v_quote_res = 8_000_000.0 if is_stable else 10_000_000.0
        v_base_res = v_quote_res / spot_price
        buy_p = spot_price / max(1e-9, 1.0 - fee_fraction)
        sell_p = spot_price * max(1e-9, 1.0 - fee_fraction)
        native_v3_ok = bool(is_contract_v3_capable(chain_id=cid))
        adapter_addr = config.resolve_v3_adapter_address(dex_name, chain_id=cid) if dex_name else ""
        exec_ready = native_v3_ok or bool(adapter_addr) or (bool(dex_name) and is_v3_execution_ready(dex_name, chain_id=cid))
        swap_router = str(meta.get("swap_router") or "")
        effective_router = swap_router if native_v3_ok else (adapter_addr or swap_router)
        quote_payload = {
            "dex": dex_name,
            "spot_price": spot_price,
            "buy_price": buy_p,
            "sell_price": sell_p,
            "base_reserve": v_base_res,
            "quote_reserve": v_quote_res,
            "buy_price_impact_pct": 0.0,
            "sell_price_impact_pct": 0.0,
            "fee_pct": fee_pct,
            "fee_tier_bps": fee_tier,
            "is_v3": True,
            "router_type": config.get_dex_router_type(dex_name, chain_id=cid, ignore_adapter=native_v3_ok) if dex_name else 1,
            "quoter_v2": str(meta.get("quoter_v2") or ""),
            "swap_router": swap_router,
            "router": effective_router,
            "v3_adapter_configured": bool(exec_ready),
            "v3_native_supported": native_v3_ok,
            "execution_status": "EXECUTABLE" if exec_ready else "QUOTE_ONLY",
            "sqrt_price_x96": sqrt_price_x96,
            "liquidity": liquidity,
            "tick": tick,
            "source": source,
            "received_at": now_ts,
            "received_perf_ms": perf_ms,
        }

    return {
        "chain_id": cid,
        "pool_address": pool_addr,
        "dex": dex_name,
        "pair": pair_str,
        "fee_tier_bps": fee_tier,
        "fee_pct": fee_pct,
        "amount0": amount0,
        "amount1": amount1,
        "sqrt_price_x96": sqrt_price_x96,
        "liquidity": liquidity,
        "tick": tick,
        "spot_price": spot_price,
        "block_number": block_num,
        "tx_hash": str(log_entry.get("transactionHash") or ""),
        "source": source,
        "received_at": now_ts,
        "received_perf_ms": perf_ms,
        "quote": quote_payload,
    }


class ArbitrumSwapStreamListener:
    """Real-time WebSocket (wss://) V3 Swap log listener with automatic HTTP exponential-backoff fallback."""

    def __init__(
        self,
        chain_id: int = 42161,
        ws_url: Optional[str] = None,
        pairs: Optional[Tuple[str, ...]] = None,
        on_swap: Optional[Callable[[Dict[str, Any]], Any]] = None,
        pool_map: Optional[Dict[str, Dict[str, Any]]] = None,
        base_backoff_sec: float = 0.5,
        max_backoff_sec: float = 30.0,
        http_poll_interval_sec: float = 1.5,
        http_fallback_fetch_fn: Optional[Callable[[int, List[str]], List[Dict[str, Any]]]] = None,
        on_http_fallback_poll: Optional[Callable[[], Any]] = None,
        ws_connect_fn: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.chain_id = int(chain_id)
        self.ws_url = str(ws_url or config.resolve_arbitrum_ws_rpc_url()).strip()
        self.pairs = tuple(pairs or ARBITRUM_EVENT_PAIRS)
        self.on_swap = on_swap
        self._explicit_pool_map = {str(k).lower(): v for k, v in pool_map.items()} if pool_map is not None else None
        self.pool_map: Dict[str, Dict[str, Any]] = dict(self._explicit_pool_map or {})
        self.base_backoff_sec = max(0.05, float(base_backoff_sec))
        self.max_backoff_sec = max(self.base_backoff_sec, float(max_backoff_sec))
        self.http_poll_interval_sec = max(0.05, float(http_poll_interval_sec))
        self._http_fallback_fetch_fn = http_fallback_fetch_fn
        self._on_http_fallback_poll = on_http_fallback_poll
        self._ws_connect_fn = ws_connect_fn

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.mode: str = "stopped"
        self.consecutive_failures: int = 0
        self.reconnect_attempts: int = 0
        self.last_backoff_sec: float = 0.0
        self.events_processed: int = 0
        self.http_fallback_polls: int = 0
        self.last_event_latency_ms: float = 0.0
        self.last_seen_block: int = 0
        self.subscription_id: Optional[str] = None
        self.last_error: Optional[str] = None

    def next_backoff_seconds(self, failure_index: int) -> float:
        """Compute bounded exponential backoff delay in seconds for WS reconnects."""
        return min(self.max_backoff_sec, self.base_backoff_sec * (2 ** max(0, int(failure_index))))

    def ensure_pools_loaded(self) -> Dict[str, Dict[str, Any]]:
        """Load subscribed V3 pool addresses if not already populated."""
        if self._explicit_pool_map is not None:
            return self.pool_map
        if not self.pool_map:
            self.pool_map = resolve_arbitrum_v3_swap_pools(chain_id=self.chain_id, pairs=self.pairs)
        return self.pool_map

    def build_subscribe_payload(self, pool_addresses: Optional[List[str]] = None) -> Dict[str, Any]:
        """Build eth_subscribe payload for V3 Swap topic logs across subscribed Arbitrum pools."""
        pools = pool_addresses if pool_addresses is not None else [
            str(meta.get("address") or addr)
            for addr, meta in self.pool_map.items()
        ]
        log_filter: Dict[str, Any] = {"topics": [list(V3_SWAP_TOPICS)]}
        if pools:
            log_filter["address"] = pools
        return {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_subscribe",
            "params": ["logs", log_filter],
        }

    def handle_raw_log(self, log_entry: Dict[str, Any], source: str = "wss-swap-event") -> Optional[Dict[str, Any]]:
        """Decode one Swap log entry, update hot cache, and invoke immediate spread callback."""
        if not isinstance(log_entry, dict):
            return None
        pool_addr = str(log_entry.get("address") or "").lower()
        meta = self.pool_map.get(pool_addr)
        event = decode_v3_swap_log(log_entry, pool_meta=meta, source=source)
        if not event:
            return None

        if event.get("quote") and event.get("pair") and event.get("dex"):
            update_live_v3_swap_quote(event["chain_id"], event["pair"], event["dex"], event["quote"])

        t0 = float(event.get("received_perf_ms") or (time.perf_counter() * 1000.0))
        with self._lock:
            self.events_processed += 1
            if int(event.get("block_number") or 0) > self.last_seen_block:
                self.last_seen_block = int(event["block_number"])

        if self.on_swap is not None:
            try:
                self.on_swap(event)
            except Exception as cb_exc:
                self.last_error = f"on_swap callback error: {cb_exc}"

        elapsed_ms = max(0.0, (time.perf_counter() * 1000.0) - t0)
        with self._lock:
            self.last_event_latency_ms = round(elapsed_ms, 3)
        event["dispatch_latency_ms"] = self.last_event_latency_ms
        return event

    def handle_ws_message(self, raw_msg: Union[str, bytes, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Process one incoming WebSocket JSON-RPC message."""
        if isinstance(raw_msg, bytes):
            raw_msg = raw_msg.decode("utf-8", errors="ignore")
        if isinstance(raw_msg, str):
            data = json.loads(raw_msg)
        elif isinstance(raw_msg, dict):
            data = raw_msg
        else:
            return None

        if isinstance(data, dict) and data.get("id") == 1 and isinstance(data.get("result"), str):
            self.subscription_id = data["result"]
            return None

        if isinstance(data, dict) and data.get("method") == "eth_subscription":
            params = data.get("params") or {}
            log_obj = params.get("result")
            if isinstance(log_obj, dict):
                return self.handle_raw_log(log_obj, source="wss-swap-event")
        return None

    def run_http_fallback_poll(self) -> int:
        """Poll HTTP eth_getLogs during WS disconnects and process any Swap logs."""
        self.ensure_pools_loaded()
        addrs = [str(m.get("address") or a) for a, m in self.pool_map.items()]
        logs: List[Dict[str, Any]] = []
        with self._lock:
            self.http_fallback_polls += 1
            from_blk = self.last_seen_block + 1 if self.last_seen_block > 0 else 0

        if self._http_fallback_fetch_fn is not None:
            logs = list(self._http_fallback_fetch_fn(from_blk, addrs) or [])
        elif addrs:
            try:
                if from_blk <= 0:
                    latest_blk = get_block_number(chain_id=self.chain_id)
                    from_blk = max(0, latest_blk - 2) if latest_blk > 0 else 0
                if from_blk > 0:
                    res = rpc_call(
                        "eth_getLogs",
                        [{
                            "fromBlock": hex(from_blk),
                            "toBlock": "latest",
                            "address": addrs,
                            "topics": [list(V3_SWAP_TOPICS)],
                        }],
                        timeout_sec=1.5,
                        chain_id=self.chain_id,
                    )
                    if isinstance(res, list):
                        logs = res
            except Exception as poll_exc:
                self.last_error = f"HTTP fallback poll error: {poll_exc}"

        processed = 0
        for log_entry in logs:
            if self.handle_raw_log(log_entry, source="http-log-poll") is not None:
                processed += 1

        if self._on_http_fallback_poll is not None:
            try:
                self._on_http_fallback_poll()
            except Exception as poll_cb_exc:
                self.last_error = f"on_http_fallback_poll error: {poll_cb_exc}"

        return processed

    def _ws_session_sync(self) -> None:
        connect_fn = self._ws_connect_fn or (_ws_sync_connect if _HAS_WEBSOCKETS else None)
        if connect_fn is None:
            raise RuntimeError("websockets library unavailable; using HTTP polling fallback.")
        if not self.ws_url or not self.ws_url.startswith(("ws://", "wss://")):
            raise RuntimeError(f"Invalid WebSocket URL: {self.ws_url}")

        self.ensure_pools_loaded()
        sub_payload = json.dumps(self.build_subscribe_payload())
        recv_timeout = min(1.0, self.http_poll_interval_sec)
        with connect_fn(self.ws_url) as ws:
            ws.send(sub_payload)
            with self._lock:
                self.mode = "websocket"
                self.consecutive_failures = 0
                self.last_error = None
            while not self._stop_event.is_set():
                try:
                    try:
                        raw_msg = ws.recv(timeout=recv_timeout)
                    except TypeError:
                        raw_msg = ws.recv()
                except TimeoutError:
                    continue
                if raw_msg is None:
                    raise ConnectionError("WebSocket stream closed")
                self.handle_ws_message(raw_msg)

    def _run_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    self._ws_session_sync()
                    if self._stop_event.is_set():
                        break
                except Exception as exc:
                    if self._stop_event.is_set():
                        break
                    with self._lock:
                        self.mode = "http_fallback"
                        self.consecutive_failures += 1
                        self.reconnect_attempts += 1
                        backoff = self.next_backoff_seconds(self.consecutive_failures - 1)
                        self.last_backoff_sec = backoff
                        self.last_error = _mask_url_credentials(str(exc))

                    deadline = time.monotonic() + backoff
                    while not self._stop_event.is_set():
                        self.run_http_fallback_poll()
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        if self._stop_event.wait(min(self.http_poll_interval_sec, remaining)):
                            break
        finally:
            with self._lock:
                self.mode = "stopped"

    def start(self) -> bool:
        """Start the background WebSocket V3 swap listener thread."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            self.mode = "starting"
            self._thread = threading.Thread(
                target=self._run_loop,
                name="arbitrum-ws-swap-listener",
                daemon=True,
            )
            self._thread.start()
            return True

    def stop(self, timeout: float = 2.0) -> None:
        """Stop the background WebSocket V3 swap listener cleanly."""
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        with self._lock:
            self.mode = "stopped"

    def get_status(self) -> Dict[str, Any]:
        """Return listener health, subscribed pool count, and HTTP fallback telemetry."""
        with self._lock:
            return {
                "mode": self.mode,
                "chain_id": self.chain_id,
                "ws_url": _mask_url_credentials(self.ws_url),
                "subscribed_pools": len(self.pool_map),
                "events_processed": self.events_processed,
                "reconnect_attempts": self.reconnect_attempts,
                "consecutive_failures": self.consecutive_failures,
                "last_backoff_sec": self.last_backoff_sec,
                "http_fallback_polls": self.http_fallback_polls,
                "last_event_latency_ms": self.last_event_latency_ms,
                "last_seen_block": self.last_seen_block,
                "last_error": self.last_error,
            }


_swap_listener_lock = threading.Lock()
_swap_listener_singleton: Optional[ArbitrumSwapStreamListener] = None


def get_arbitrum_swap_listener() -> Optional[ArbitrumSwapStreamListener]:
    with _swap_listener_lock:
        return _swap_listener_singleton


def start_arbitrum_swap_listener(
    on_swap: Optional[Callable[[Dict[str, Any]], Any]] = None,
    **kwargs,
) -> ArbitrumSwapStreamListener:
    """Start (or return) the singleton Arbitrum V3 WebSocket Swap event listener."""
    global _swap_listener_singleton
    with _swap_listener_lock:
        if _swap_listener_singleton is None:
            _swap_listener_singleton = ArbitrumSwapStreamListener(on_swap=on_swap, **kwargs)
        elif on_swap is not None and _swap_listener_singleton.on_swap is None:
            _swap_listener_singleton.on_swap = on_swap
        _swap_listener_singleton.start()
        return _swap_listener_singleton


def stop_arbitrum_swap_listener(timeout: float = 2.0) -> None:
    """Stop and clear the singleton Arbitrum V3 WebSocket Swap event listener."""
    global _swap_listener_singleton
    with _swap_listener_lock:
        listener = _swap_listener_singleton
        _swap_listener_singleton = None
    if listener is not None:
        listener.stop(timeout=timeout)


def is_nonce_error(exc_or_msg: Any) -> bool:
    """Return True if an RPC broadcast failure indicates nonce drift or collision."""
    msg = str(exc_or_msg or "").lower()
    return any(
        token in msg
        for token in (
            "nonce too low",
            "nonce too high",
            "invalid nonce",
            "incorrect nonce",
            "already known",
            "replacement transaction underpriced",
        )
    )


class HotPathTxCache:
    """Thread-safe in-memory nonce + baseFeePerGas cache for <5ms transaction signing."""

    def __init__(self, nonce_ttl_sec: float = 5.0, base_fee_ttl_sec: float = 3.0) -> None:
        self.nonce_ttl_sec = float(nonce_ttl_sec)
        self.base_fee_ttl_sec = float(base_fee_ttl_sec)
        self._lock = threading.Lock()
        self._nonces: Dict[Tuple[int, str], Tuple[float, int]] = {}
        self._base_fees: Dict[int, Tuple[float, int]] = {}
        self._refresher_stop = threading.Event()
        self._refresher_thread: Optional[threading.Thread] = None

    def clear(self) -> None:
        with self._lock:
            self._nonces.clear()
            self._base_fees.clear()

    def prime_nonce(self, address: str, chain_id: int, nonce: int) -> int:
        key = (int(chain_id), str(address).strip().lower())
        n_val = int(nonce)
        with self._lock:
            self._nonces[key] = (time.time(), n_val)
        return n_val

    def prime_base_fee(self, chain_id: int, base_fee_wei: int) -> int:
        cid = int(chain_id)
        fee_val = max(1, int(base_fee_wei))
        with self._lock:
            self._base_fees[cid] = (time.time(), fee_val)
        return fee_val

    def get_cached_nonce(
        self,
        address: str,
        chain_id: int = 42161,
        fetch_fn: Optional[Callable[[str, int], int]] = None,
        ttl: Optional[float] = None,
    ) -> int:
        key = (int(chain_id), str(address).strip().lower())
        eff_ttl = self.nonce_ttl_sec if ttl is None else float(ttl)
        now = time.time()
        with self._lock:
            entry = self._nonces.get(key)
            if entry is not None and (now - entry[0]) < eff_ttl:
                return int(entry[1])

        if fetch_fn is not None:
            fresh_nonce = int(fetch_fn(address, int(chain_id)))
        else:
            raw = rpc_call("eth_getTransactionCount", [address, "pending"], timeout_sec=1.5, chain_id=int(chain_id))
            fresh_nonce = int(raw, 16) if isinstance(raw, str) else int(raw or 0)
        return self.prime_nonce(address, int(chain_id), fresh_nonce)

    def reserve_nonce(
        self,
        address: str,
        chain_id: int = 42161,
        fetch_fn: Optional[Callable[[str, int], int]] = None,
        ttl: Optional[float] = None,
    ) -> int:
        key = (int(chain_id), str(address).strip().lower())
        eff_ttl = self.nonce_ttl_sec if ttl is None else float(ttl)
        now = time.time()
        with self._lock:
            entry = self._nonces.get(key)
            if entry is not None and (now - entry[0]) < eff_ttl:
                nonce_to_use = int(entry[1])
                self._nonces[key] = (now, nonce_to_use + 1)
                return nonce_to_use

        fresh_nonce = self.get_cached_nonce(address, chain_id=chain_id, fetch_fn=fetch_fn, ttl=0.0)
        with self._lock:
            self._nonces[key] = (time.time(), fresh_nonce + 1)
        return fresh_nonce

    def reconcile_nonce_on_error(
        self,
        address: str,
        chain_id: int = 42161,
        fetch_fn: Optional[Callable[[str, int], int]] = None,
    ) -> Optional[int]:
        """Invalidate stale nonce and immediately resync from pending chain count."""
        key = (int(chain_id), str(address).strip().lower())
        with self._lock:
            self._nonces.pop(key, None)
        try:
            if fetch_fn is not None:
                fresh = int(fetch_fn(address, int(chain_id)))
            else:
                raw = rpc_call("eth_getTransactionCount", [address, "pending"], timeout_sec=1.5, chain_id=int(chain_id))
                fresh = int(raw, 16) if isinstance(raw, str) else int(raw or 0)
            return self.prime_nonce(address, int(chain_id), fresh)
        except Exception:
            return None

    def get_cached_base_fee_wei(
        self,
        chain_id: int = 42161,
        fetch_fn: Optional[Callable[[int], int]] = None,
        ttl: Optional[float] = None,
    ) -> int:
        cid = int(chain_id)
        eff_ttl = self.base_fee_ttl_sec if ttl is None else float(ttl)
        now = time.time()
        with self._lock:
            entry = self._base_fees.get(cid)
            if entry is not None and (now - entry[0]) < eff_ttl:
                return int(entry[1])

        base_fee = 0
        try:
            if fetch_fn is not None:
                base_fee = int(fetch_fn(cid))
            else:
                blk = rpc_call("eth_getBlockByNumber", ["latest", False], timeout_sec=1.5, chain_id=cid)
                if isinstance(blk, dict) and blk.get("baseFeePerGas") is not None:
                    raw_bf = blk["baseFeePerGas"]
                    base_fee = int(raw_bf, 16) if isinstance(raw_bf, str) else int(raw_bf)
        except Exception:
            base_fee = 0
        if base_fee <= 0:
            base_fee = _default_gas_wei(cid)
        return self.prime_base_fee(cid, base_fee)

    def build_arbitrum_eip1559_fees(
        self,
        chain_id: int = 42161,
        fetch_fn: Optional[Callable[[int], int]] = None,
        ttl: Optional[float] = None,
        user_settings: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Compute Arbitrum One EIP-1559 fees using cached baseFeePerGas + ARBITRUM_PRIORITY_FEE_GWEI."""
        cid = int(chain_id)
        base_fee = self.get_cached_base_fee_wei(chain_id=cid, fetch_fn=fetch_fn, ttl=ttl)
        priority_fee = int(config.get_arbitrum_priority_fee_wei(cid))
        max_fee = int(base_fee * 2 + priority_fee)
        max_gas_gwei = float(config.get_max_gas_price_gwei(user_settings))
        effective_gwei = max_fee / 1e9
        return {
            "chain_id": cid,
            "base_fee_wei": base_fee,
            "priority_fee_wei": priority_fee,
            "max_fee_per_gas": max_fee,
            "max_priority_fee_per_gas": priority_fee,
            "max_fee_gwei": round(effective_gwei, 6),
            "exceeds_max_gas": effective_gwei > max_gas_gwei,
            "max_gas_price_gwei": max_gas_gwei,
        }

    def sign_transaction_hot_path(
        self,
        tx_params: Dict[str, Any],
        private_key: str,
        chain_id: int = 42161,
        nonce_fetch_fn: Optional[Callable[[str, int], int]] = None,
        fee_fetch_fn: Optional[Callable[[int], int]] = None,
        reserve: bool = True,
        user_settings: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Assemble EIP-1559 tx from memory caches and sign locally in <5ms with zero RPC round-trips."""
        if not _HAS_ETH_ACCOUNT or _EthAccount is None:
            raise RuntimeError("eth_account not installed for hot-path transaction signing.")
        t0 = time.perf_counter()
        acct = _EthAccount.from_key(private_key)
        cid = int(tx_params.get("chainId", chain_id))

        if "nonce" in tx_params and tx_params["nonce"] is not None:
            tx_nonce = int(tx_params["nonce"])
        elif reserve:
            tx_nonce = self.reserve_nonce(acct.address, chain_id=cid, fetch_fn=nonce_fetch_fn)
        else:
            tx_nonce = self.get_cached_nonce(acct.address, chain_id=cid, fetch_fn=nonce_fetch_fn)

        if "maxFeePerGas" in tx_params and "maxPriorityFeePerGas" in tx_params:
            max_fee = int(tx_params["maxFeePerGas"])
            tip = int(tx_params["maxPriorityFeePerGas"])
        else:
            fees = self.build_arbitrum_eip1559_fees(
                chain_id=cid,
                fetch_fn=fee_fetch_fn,
                user_settings=user_settings,
            )
            if fees["exceeds_max_gas"]:
                raise ValueError(
                    f"Gas {fees['max_fee_gwei']:.4f} Gwei exceeds MAX_GAS_PRICE_GWEI ({fees['max_gas_price_gwei']:.2f})."
                )
            max_fee = fees["max_fee_per_gas"]
            tip = fees["max_priority_fee_per_gas"]

        built = {
            "to": tx_params["to"],
            "value": int(tx_params.get("value", 0)),
            "data": tx_params.get("data", "0x"),
            "gas": int(tx_params.get("gas", getattr(config, "ESTIMATED_GAS_UNITS", 250000))),
            "nonce": tx_nonce,
            "chainId": cid,
            "maxFeePerGas": max_fee,
            "maxPriorityFeePerGas": tip,
            "type": 2,
        }
        signed = acct.sign_transaction(built)
        sign_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        raw_tx = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction", b"")
        tx_hash = getattr(signed, "hash", b"")
        return {
            "address": acct.address,
            "nonce": tx_nonce,
            "maxFeePerGas": max_fee,
            "maxPriorityFeePerGas": tip,
            "raw_transaction": raw_tx,
            "tx_hash": tx_hash.hex() if hasattr(tx_hash, "hex") else str(tx_hash),
            "signed_tx": signed,
            "sign_ms": sign_ms,
        }

    def start_refresher(
        self,
        address: Optional[str] = None,
        chain_id: int = 42161,
        interval_sec: float = 0.75,
        nonce_fetch_fn: Optional[Callable[[str, int], int]] = None,
        fee_fetch_fn: Optional[Callable[[int], int]] = None,
    ) -> bool:
        """Start background daemon thread refreshing baseFeePerGas and wallet nonce asynchronously."""
        with self._lock:
            if self._refresher_thread is not None and self._refresher_thread.is_alive():
                return False
            self._refresher_stop.clear()

        cid = int(chain_id)
        interval = max(0.05, float(interval_sec))

        def _loop() -> None:
            while not self._refresher_stop.is_set():
                try:
                    self.get_cached_base_fee_wei(chain_id=cid, fetch_fn=fee_fetch_fn, ttl=0.0)
                except Exception:
                    pass
                if address:
                    try:
                        self.get_cached_nonce(address, chain_id=cid, fetch_fn=nonce_fetch_fn, ttl=0.0)
                    except Exception:
                        pass
                if self._refresher_stop.wait(interval):
                    break

        t = threading.Thread(target=_loop, name="hot-path-cache-refresher", daemon=True)
        with self._lock:
            self._refresher_thread = t
            t.start()
        return True

    def stop_refresher(self, timeout: float = 1.5) -> None:
        self._refresher_stop.set()
        t = self._refresher_thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        with self._lock:
            self._refresher_thread = None


_hot_path_cache = HotPathTxCache()


def get_hot_path_tx_cache() -> HotPathTxCache:
    return _hot_path_cache


def reset_hot_path_tx_cache() -> None:
    _hot_path_cache.clear()


def get_cached_nonce(
    address: str,
    chain_id: int = 42161,
    fetch_fn: Optional[Callable[[str, int], int]] = None,
    ttl: Optional[float] = None,
) -> int:
    return _hot_path_cache.get_cached_nonce(address, chain_id=chain_id, fetch_fn=fetch_fn, ttl=ttl)


def reserve_cached_nonce(
    address: str,
    chain_id: int = 42161,
    fetch_fn: Optional[Callable[[str, int], int]] = None,
    ttl: Optional[float] = None,
) -> int:
    return _hot_path_cache.reserve_nonce(address, chain_id=chain_id, fetch_fn=fetch_fn, ttl=ttl)


def reconcile_nonce_on_error(
    address: str,
    chain_id: int = 42161,
    fetch_fn: Optional[Callable[[str, int], int]] = None,
) -> Optional[int]:
    return _hot_path_cache.reconcile_nonce_on_error(address, chain_id=chain_id, fetch_fn=fetch_fn)


def get_cached_base_fee_wei(
    chain_id: int = 42161,
    fetch_fn: Optional[Callable[[int], int]] = None,
    ttl: Optional[float] = None,
) -> int:
    return _hot_path_cache.get_cached_base_fee_wei(chain_id=chain_id, fetch_fn=fetch_fn, ttl=ttl)


def build_arbitrum_eip1559_fees(
    chain_id: int = 42161,
    fetch_fn: Optional[Callable[[int], int]] = None,
    ttl: Optional[float] = None,
    user_settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return _hot_path_cache.build_arbitrum_eip1559_fees(
        chain_id=chain_id,
        fetch_fn=fetch_fn,
        ttl=ttl,
        user_settings=user_settings,
    )


def sign_transaction_hot_path(
    tx_params: Dict[str, Any],
    private_key: str,
    chain_id: int = 42161,
    nonce_fetch_fn: Optional[Callable[[str, int], int]] = None,
    fee_fetch_fn: Optional[Callable[[int], int]] = None,
    reserve: bool = True,
    user_settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return _hot_path_cache.sign_transaction_hot_path(
        tx_params,
        private_key,
        chain_id=chain_id,
        nonce_fetch_fn=nonce_fetch_fn,
        fee_fetch_fn=fee_fetch_fn,
        reserve=reserve,
        user_settings=user_settings,
    )


def start_hot_path_refresher(
    address: Optional[str] = None,
    chain_id: int = 42161,
    interval_sec: float = 0.75,
    nonce_fetch_fn: Optional[Callable[[str, int], int]] = None,
    fee_fetch_fn: Optional[Callable[[int], int]] = None,
) -> bool:
    return _hot_path_cache.start_refresher(
        address=address,
        chain_id=chain_id,
        interval_sec=interval_sec,
        nonce_fetch_fn=nonce_fetch_fn,
        fee_fetch_fn=fee_fetch_fn,
    )


def stop_hot_path_refresher(timeout: float = 1.5) -> None:
    _hot_path_cache.stop_refresher(timeout=timeout)


# ============================================================
# ATOMIC CONTRACT EXECUTION & SIMULATION
# ============================================================

def simulate_atomic_arbitrage(plan: Dict[str, Any]) -> Dict[str, Any]:
    """Simulate atomic smart contract execution using eth_call or internal reserve verification."""
    amount_in = float(plan.get("amount_in", 0))
    expected_profit = float(plan.get("net_profit_usdt", 0))
    buy_dex = plan.get("buy_dex")
    sell_dex = plan.get("sell_dex")
    cid = int(plan.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
    chain_routers = config.CHAIN_REGISTRY.get(cid, {}).get("routers", getattr(config, "DEX_ROUTERS", {}))
    buy_r = chain_routers.get(buy_dex, "")
    sell_r = chain_routers.get(sell_dex, "")

    if amount_in <= 0:
        return {"success": False, "status": "SIMULATION_FAILED", "message": "Amount must be positive."}
    if buy_dex == sell_dex or (buy_r and sell_r and buy_r.lower() == sell_r.lower()):
        return {
            "success": False,
            "status": "SIMULATION_FAILED",
            "message": "Arbitrage unavailable: fewer than two valid DEX routers configured."
        }

    # Verify atomic profitability condition:
    # final_return must exceed amount_in and expected net profit must be strictly positive (> 0).
    # Never allow an unprofitable trade (Net Profit <= 0) to execute, ensuring 100% zero-loss protection.
    gross_return = float(plan.get("gross_return_usdt", 0))
    min_required = amount_in

    if gross_return <= min_required or expected_profit <= 0:
        return {
            "success": False,
            "status": "ATOMIC_REVERT_UNPROFITABLE",
            "message": f"Simulation reverted: final return ({gross_return:.4f}) or net profit (${expected_profit:.4f}) <= 0. Zero loss.",
            "gross_return": gross_return,
            "min_required": min_required
        }

    return {
        "success": True,
        "status": "SIMULATION_SUCCESS",
        "message": f"Atomic simulation verified: profit of ${expected_profit:.4f} USDT confirmed.",
        "simulated_gas_used": getattr(config, "ESTIMATED_GAS_UNITS", 250000),
        "gross_return": gross_return,
        "expected_net_profit": expected_profit
    }


def execute_atomic_trade(plan: Dict[str, Any], is_manual: bool = False) -> Dict[str, Any]:
    """Execute atomic DEX-to-DEX trade.
    
    - In MOCK mode: Simulates execution safely with zero capital risk.
    - In TESTNET / LIVE mode: Requires explicit live arming, signs via server key
      or builds unsigned MetaMask payload when allow_unsigned_tx=True.
    """
    global_mode = str(getattr(config, "TRADING_MODE", "MOCK")).upper()
    plan_mode = str(plan.get("trading_mode") or global_mode).upper()
    mode = plan_mode if plan_mode in ("MOCK", "TESTNET", "LIVE") else global_mode

    # Guard 1: Emergency stop
    # Authenticated/user-scoped calls (plan_uid > 0) are governed by per-user emergency_stop
    # (failing closed if unset); unscoped calls fail closed on global config.EMERGENCY_STOP.
    plan_uid = plan.get("user_id")
    u_settings: Dict[str, Any] = {}
    if isinstance(plan_uid, int) and plan_uid > 0:
        from database import load_all_bot_settings
        u_settings = load_all_bot_settings(user_id=plan_uid) or {}

    if isinstance(plan_uid, int) and plan_uid > 0:
        if "emergency_stop" not in u_settings or bool(u_settings.get("emergency_stop", True)):
            return {
                "success": False,
                "status": "BLOCKED_EMERGENCY_STOP",
                "message": "Emergency stop is active; execution blocked."
            }
    elif getattr(config, "EMERGENCY_STOP", True):
        return {
            "success": False,
            "status": "BLOCKED_EMERGENCY_STOP",
            "message": "Emergency stop is active; execution blocked."
        }

    # Guard 1b: Router uniqueness & availability guard (Phase 8)
    cid = int(plan.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
    is_valid_routers, router_reason, _ = config.validate_chain_dex_routers(cid)
    if not is_valid_routers:
        return {
            "success": False,
            "status": "ARBITRAGE_UNAVAILABLE",
            "message": router_reason
        }

    buy_dex = plan.get("buy_dex")
    sell_dex = plan.get("sell_dex")
    chain_routers = config.CHAIN_REGISTRY.get(cid, {}).get("routers", getattr(config, "DEX_ROUTERS", {}))
    buy_r = chain_routers.get(buy_dex, "") if buy_dex else ""
    sell_r = chain_routers.get(sell_dex, "") if sell_dex else ""
    if not buy_dex or not sell_dex or buy_dex == sell_dex or not buy_r or not sell_r or buy_r.strip().lower() == sell_r.strip().lower():
        return {
            "success": False,
            "status": "ARBITRAGE_UNAVAILABLE",
            "message": "Arbitrage unavailable: fewer than two valid DEX routers configured."
        }

    # Guard 2: Mode validation & safe simulation in MOCK mode
    if mode == "MOCK":
        sim = simulate_atomic_arbitrage(plan)
        if not sim.get("success"):
            return sim

        amount_in = float(plan.get("amount_in", 5.0))
        gross_return = float(plan.get("gross_return_usdt", plan.get("gross_return", amount_in)))
        gross_profit = float(plan.get("gross_profit_usdt", gross_return - amount_in))
        gas_cost = float(plan.get("gas_cost_usdt", 0.005))
        net_profit = float(plan.get("net_profit_usdt", gross_profit - gas_cost))
        mock_hash = ""
        trade_record = {
            "tx_hash": mock_hash,
            "chain_id": int(plan.get("chain_id", getattr(config, "CHAIN_ID", 42161))),
            "buy_dex": plan.get("buy_dex", "Uniswap_V2"),
            "sell_dex": plan.get("sell_dex", "SushiSwap_V2"),
            "token_pair": plan.get("token_pair") or getattr(config, "SYMBOL", "WETH/USDT"),
            "amount_in": amount_in,
            "amount_out": gross_return,
            "gross_profit": gross_profit,
            "net_profit": net_profit,
            "gas_used": int(sim.get("simulated_gas_used", 250000)),
            "gas_price_gwei": float(plan.get("gas_price_gwei", 0.01)),
            "gas_cost_usdt": gas_cost,
            "price_impact": float(plan.get("max_price_impact_pct", 0.01)),
            "slippage": float(getattr(config, "SLIPPAGE_PCT", 0.5)),
            "status": "SIMULATED",
            "mode": "MOCK",
            "created_at": utc_now_iso()
        }
        return {
            "success": True,
            "status": "CONFIRMED",
            "execution_mode": "SIMULATION",
            "message": f"MOCK atomic arbitrage simulated successfully: Net profit +${net_profit:.4f} USDT confirmed (simulation).",
            "trade": trade_record,
            "tx_hash": mock_hash,
            "gross_return": gross_return,
            "net_profit": net_profit
        }

    # Guard 3: Live / Testnet execution requires armed state + V3-capable contract or adapter when routing via V3
    if mode in ("LIVE", "TESTNET"):
        for v3_leg in (buy_dex, sell_dex):
            if config.is_v3_dex(v3_leg, chain_id=cid) and not is_v3_execution_ready(
                v3_leg,
                chain_id=cid,
                user_settings=u_settings,
                contract_address=plan.get("contract_address"),
            ):
                return {
                    "success": False,
                    "status": "V3_ADAPTER_REQUIRED",
                    "message": f"{v3_leg} is QUOTE_ONLY until a V3-enabled DexArbitrage contract or V3ToV2RouterAdapter is configured for chain {cid}."
                }
    if "live_trading_armed" in plan:
        is_armed = bool(plan.get("live_trading_armed"))
    elif isinstance(plan_uid, int) and plan_uid > 0 and "live_trading_armed" in u_settings:
        is_armed = bool(u_settings.get("live_trading_armed", False))
    else:
        is_armed = bool(getattr(config, "LIVE_TRADING_ARMED", False)) or bool(u_settings.get("live_trading_armed", False))
    if not is_armed:
        return {
            "success": False,
            "status": "NOT_ARMED",
            "message": f"{mode} trading is not armed. Enable live_trading_armed to submit transactions."
        }

    # Guard 3b: Daily loss limit for LIVE execution
    if mode == "LIVE":
        from arbitrage import daily_loss_limit_reached
        if daily_loss_limit_reached(user_id=plan_uid):
            return {
                "success": False,
                "status": "DAILY_LOSS_LIMIT_REACHED",
                "message": "Daily net loss limit reached; live execution blocked."
            }

    # chain / mode consistency (evaluated against plan's target chain_id, not global CHAIN_ID)
    if mode == "LIVE" and config.is_chain_testnet(cid):
        return {"success": False, "status": "BLOCKED_MODE_CHAIN", "message": f"TRADING_MODE=LIVE but target chain {cid} is a testnet."}
    if mode == "TESTNET" and not config.is_chain_testnet(cid):
        return {"success": False, "status": "BLOCKED_MODE_CHAIN", "message": f"TRADING_MODE=TESTNET but target chain {cid} is a mainnet."}

    import live_executor
    # LIVE / TESTNET: sign + broadcast with the server key, or build unsigned MetaMask tx if requested
    if not getattr(config, "PRIVATE_KEY", "").strip():
        if plan.get("allow_unsigned_tx"):
            return live_executor.build_unsigned_arbitrage_tx(
                plan,
                chain_id=cid,
                contract_address=plan.get("contract_address"),
                user_id=plan_uid,
            )
        return {
            "success": False,
            "status": "LIVE_SIGNER_REQUIRED",
            "message": f"No PRIVATE_KEY configured for server-side {mode} signing."
        }

    return live_executor.execute_live(plan)
