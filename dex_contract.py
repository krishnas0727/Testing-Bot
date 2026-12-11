"""DEX Contract ABI and Smart Contract Interface.

Provides complete ABI definitions, 4-byte selectors, and encoding/decoding
utilities for Uniswap V2, SushiSwap V2, ERC-20 tokens, and DexArbitrage.sol.
"""
import json
import os
from typing import Dict, Any, List, Optional

# ============================================================
# ERC-20 ABI
# ============================================================
ERC20_ABI = [
    {
        "constant": True,
        "inputs": [{"name": "_owner", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "balance", "type": "uint256"}],
        "type": "function"
    },
    {
        "constant": True,
        "inputs": [],
        "name": "decimals",
        "outputs": [{"name": "", "type": "uint8"}],
        "type": "function"
    },
    {
        "constant": True,
        "inputs": [],
        "name": "symbol",
        "outputs": [{"name": "", "type": "string"}],
        "type": "function"
    },
    {
        "constant": True,
        "inputs": [
            {"name": "_owner", "type": "address"},
            {"name": "_spender", "type": "address"}
        ],
        "name": "allowance",
        "outputs": [{"name": "remaining", "type": "uint256"}],
        "type": "function"
    },
    {
        "constant": False,
        "inputs": [
            {"name": "_spender", "type": "address"},
            {"name": "_value", "type": "uint256"}
        ],
        "name": "approve",
        "outputs": [{"name": "success", "type": "bool"}],
        "type": "function"
    },
    {
        "constant": False,
        "inputs": [
            {"name": "_to", "type": "address"},
            {"name": "_value", "type": "uint256"}
        ],
        "name": "transfer",
        "outputs": [{"name": "success", "type": "bool"}],
        "type": "function"
    }
]

# ============================================================
# UNISWAP / SUSHISWAP V2 PAIR ABI
# ============================================================
UNISWAP_V2_PAIR_ABI = [
    {
        "constant": True,
        "inputs": [],
        "name": "getReserves",
        "outputs": [
            {"name": "_reserve0", "type": "uint112"},
            {"name": "_reserve1", "type": "uint112"},
            {"name": "_blockTimestampLast", "type": "uint32"}
        ],
        "payable": False,
        "stateMutability": "view",
        "type": "function"
    },
    {
        "constant": True,
        "inputs": [],
        "name": "token0",
        "outputs": [{"name": "", "type": "address"}],
        "payable": False,
        "stateMutability": "view",
        "type": "function"
    },
    {
        "constant": True,
        "inputs": [],
        "name": "token1",
        "outputs": [{"name": "", "type": "address"}],
        "payable": False,
        "stateMutability": "view",
        "type": "function"
    }
]

# ============================================================
# UNISWAP / SUSHISWAP V2 ROUTER ABI
# ============================================================
UNISWAP_V2_ROUTER_ABI = [
    {
        "inputs": [
            {"internalType": "uint256", "name": "amountIn", "type": "uint256"},
            {"internalType": "address[]", "name": "path", "type": "address[]"}
        ],
        "name": "getAmountsOut",
        "outputs": [
            {"internalType": "uint256[]", "name": "amounts", "type": "uint256[]"}
        ],
        "stateMutability": "view",
        "type": "function"
    },
    {
        "inputs": [
            {"internalType": "uint256", "name": "amountIn", "type": "uint256"},
            {"internalType": "uint256", "name": "amountOutMin", "type": "uint256"},
            {"internalType": "address[]", "name": "path", "type": "address[]"},
            {"internalType": "address", "name": "to", "type": "address"},
            {"internalType": "uint256", "name": "deadline", "type": "uint256"}
        ],
        "name": "swapExactTokensForTokens",
        "outputs": [
            {"internalType": "uint256[]", "name": "amounts", "type": "uint256[]"}
        ],
        "stateMutability": "nonpayable",
        "type": "function"
    },
    {
        "inputs": [],
        "name": "factory",
        "outputs": [{"internalType": "address", "name": "", "type": "address"}],
        "stateMutability": "view",
        "type": "function"
    },
    {
        "inputs": [],
        "name": "WETH",
        "outputs": [{"internalType": "address", "name": "", "type": "address"}],
        "stateMutability": "view",
        "type": "function"
    }
]

# ============================================================
# UNISWAP / SUSHISWAP V2 FACTORY ABI
# ============================================================
UNISWAP_V2_FACTORY_ABI = [
    {
        "inputs": [
            {"internalType": "address", "name": "tokenA", "type": "address"},
            {"internalType": "address", "name": "tokenB", "type": "address"}
        ],
        "name": "getPair",
        "outputs": [{"internalType": "address", "name": "pair", "type": "address"}],
        "stateMutability": "view",
        "type": "function"
    }
]

# ============================================================
# DEX ARBITRAGE SMART CONTRACT ABI
# ============================================================
_ARBITRAGE_PARAMS_V2_TYPE = {
    "components": [
        {"internalType": "address", "name": "routerBuy", "type": "address"},
        {"internalType": "address", "name": "routerSell", "type": "address"},
        {"internalType": "address", "name": "tokenIn", "type": "address"},
        {"internalType": "address", "name": "tokenOut", "type": "address"},
        {"internalType": "uint256", "name": "amountIn", "type": "uint256"},
        {"internalType": "uint256", "name": "minAmountOutLeg1", "type": "uint256"},
        {"internalType": "uint256", "name": "minProfit", "type": "uint256"},
        {"internalType": "uint256", "name": "deadline", "type": "uint256"}
    ],
    "internalType": "struct DexArbitrage.ArbitrageParams",
    "name": "params",
    "type": "tuple"
}

_ARBITRAGE_PARAMS_V3_TYPE = {
    "components": [
        {"internalType": "address", "name": "routerBuy", "type": "address"},
        {"internalType": "address", "name": "routerSell", "type": "address"},
        {"internalType": "address", "name": "quoterBuy", "type": "address"},
        {"internalType": "address", "name": "quoterSell", "type": "address"},
        {"internalType": "address", "name": "tokenIn", "type": "address"},
        {"internalType": "address", "name": "tokenOut", "type": "address"},
        {"internalType": "uint256", "name": "amountIn", "type": "uint256"},
        {"internalType": "uint256", "name": "minAmountOutLeg1", "type": "uint256"},
        {"internalType": "uint256", "name": "minProfit", "type": "uint256"},
        {"internalType": "uint256", "name": "deadline", "type": "uint256"},
        {"internalType": "uint8", "name": "buyRouterType", "type": "uint8"},
        {"internalType": "uint8", "name": "sellRouterType", "type": "uint8"},
        {"internalType": "uint24", "name": "buyFee", "type": "uint24"},
        {"internalType": "uint24", "name": "sellFee", "type": "uint24"}
    ],
    "internalType": "struct DexArbitrage.ArbitrageParamsV3",
    "name": "params",
    "type": "tuple"
}

_SIMULATE_OUTPUTS = [
    {"internalType": "bool", "name": "profitable", "type": "bool"},
    {"internalType": "uint256", "name": "expectedProfit", "type": "uint256"},
    {"internalType": "uint256", "name": "leg1Output", "type": "uint256"},
    {"internalType": "uint256", "name": "leg2Output", "type": "uint256"}
]

DEX_ARBITRAGE_ABI = [
    {
        "inputs": [],
        "stateMutability": "nonpayable",
        "type": "constructor"
    },
    {
        "inputs": [_ARBITRAGE_PARAMS_V2_TYPE],
        "name": "executeArbitrage",
        "outputs": [{"internalType": "uint256", "name": "netProfit", "type": "uint256"}],
        "stateMutability": "nonpayable",
        "type": "function"
    },
    {
        "inputs": [_ARBITRAGE_PARAMS_V3_TYPE],
        "name": "executeArbitrage",
        "outputs": [{"internalType": "uint256", "name": "netProfit", "type": "uint256"}],
        "stateMutability": "nonpayable",
        "type": "function"
    },
    {
        "inputs": [_ARBITRAGE_PARAMS_V3_TYPE],
        "name": "executeArbitrageV3",
        "outputs": [{"internalType": "uint256", "name": "netProfit", "type": "uint256"}],
        "stateMutability": "nonpayable",
        "type": "function"
    },
    {
        "inputs": [_ARBITRAGE_PARAMS_V2_TYPE],
        "name": "simulateArbitrage",
        "outputs": _SIMULATE_OUTPUTS,
        "stateMutability": "view",
        "type": "function"
    },
    {
        "inputs": [_ARBITRAGE_PARAMS_V3_TYPE],
        "name": "simulateArbitrage",
        "outputs": _SIMULATE_OUTPUTS,
        "stateMutability": "view",
        "type": "function"
    },
    {
        "inputs": [_ARBITRAGE_PARAMS_V3_TYPE],
        "name": "simulateArbitrageV3",
        "outputs": _SIMULATE_OUTPUTS,
        "stateMutability": "view",
        "type": "function"
    },
    {
        "inputs": [],
        "name": "supportsV3",
        "outputs": [{"internalType": "bool", "name": "", "type": "bool"}],
        "stateMutability": "pure",
        "type": "function"
    },
    {
        "inputs": [],
        "name": "owner",
        "outputs": [{"internalType": "address", "name": "", "type": "address"}],
        "stateMutability": "view",
        "type": "function"
    },
    {
        "inputs": [],
        "name": "paused",
        "outputs": [{"internalType": "bool", "name": "", "type": "bool"}],
        "stateMutability": "view",
        "type": "function"
    },
    {
        "inputs": [],
        "name": "togglePause",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function"
    },
    {
        "inputs": [
            {"internalType": "address", "name": "token", "type": "address"},
            {"internalType": "uint256", "name": "amount", "type": "uint256"}
        ],
        "name": "withdrawToken",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function"
    },
    {
        "inputs": [],
        "name": "withdrawETH",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function"
    }
]

# ============================================================
# FUNCTION SELECTORS & HELPERS
# ============================================================

# Keccak-256 4-byte function selectors
SELECTOR_GET_RESERVES = "0x0902f1ac"
SELECTOR_GET_AMOUNTS_OUT = "0xd06ca61f"
SELECTOR_SWAP_EXACT_TOKENS = "0x38ed1739"
SELECTOR_GET_PAIR = "0xe6a43905"
SELECTOR_BALANCE_OF = "0x70a08231"
SELECTOR_DECIMALS = "0x313ce567"
SELECTOR_SYMBOL = "0x95d89b41"
SELECTOR_ALLOWANCE = "0xdd62ed3e"
SELECTOR_APPROVE = "0x095ea7b3"
SELECTOR_SIMULATE_ARBITRAGE = "0xc855775e"
SELECTOR_EXECUTE_ARBITRAGE = "0x01eab9d5"
SELECTOR_SIMULATE_ARBITRAGE_V3 = "0x08cd3ece"
SELECTOR_EXECUTE_ARBITRAGE_V3_PARAMS = "0x8b9065c5"
SELECTOR_EXECUTE_ARBITRAGE_V3 = "0x3804a770"
SELECTOR_SUPPORTS_V3 = "0xf05ee0aa"
SELECTOR_V3_EXACT_INPUT_SINGLE_02 = "0x04e45aaf"
SELECTOR_PANCAKE_EXACT_INPUT_SINGLE = "0x414bf389"
SELECTOR_ALGEBRA_EXACT_INPUT_SINGLE = "0xbc651188"


def pad_address(address: str) -> str:
    """Pad an EVM address to 32 bytes (64 hex characters)."""
    clean = address.lower().replace("0x", "").strip()
    return clean.rjust(64, "0")


def pad_uint256(value: int) -> str:
    """Pad an integer to 32 bytes (64 hex characters)."""
    h = hex(int(value)).replace("0x", "")
    return h.rjust(64, "0")


def encode_balance_of(account: str) -> str:
    """Encode calldata for ERC20 balanceOf(address)."""
    return SELECTOR_BALANCE_OF + pad_address(account)


def encode_allowance(owner: str, spender: str) -> str:
    """Encode calldata for ERC20 allowance(address,address)."""
    return SELECTOR_ALLOWANCE + pad_address(owner) + pad_address(spender)


def encode_approve(spender: str, amount: int) -> str:
    """Encode calldata for ERC20 approve(address,uint256)."""
    return SELECTOR_APPROVE + pad_address(spender) + pad_uint256(amount)


def encode_get_pair(tokenA: str, tokenB: str) -> str:
    """Encode calldata for IUniswapV2Factory getPair(address,address)."""
    return SELECTOR_GET_PAIR + pad_address(tokenA) + pad_address(tokenB)


def decode_get_reserves(hex_data: str):
    """Decode returned data from getReserves() -> (reserve0, reserve1, blockTimestampLast)."""
    clean = hex_data.replace("0x", "")
    if len(clean) < 192:
        return None
    r0 = int(clean[0:64], 16)
    r1 = int(clean[64:128], 16)
    ts = int(clean[128:192], 16)
    return r0, r1, ts


def decode_uint256(hex_data: str) -> int:
    """Decode a single uint256 from return data."""
    clean = hex_data.replace("0x", "")
    if not clean:
        return 0
    return int(clean[-64:], 16)


def decode_address(hex_data: str) -> str:
    """Decode an EVM address from 32-byte word."""
    clean = hex_data.replace("0x", "")
    if len(clean) < 40:
        return "0x0000000000000000000000000000000000000000"
    return "0x" + clean[-40:]


# ============================================================
# MODULE 7: ARBITRAGE EXECUTOR CONTRACT ABI
# ============================================================
ARBITRAGE_EXECUTOR_ABI = [
    {
        "inputs": [
            {"internalType": "address", "name": "_admin", "type": "address"},
            {"internalType": "address", "name": "_treasury", "type": "address"}
        ],
        "stateMutability": "nonpayable",
        "type": "constructor"
    },
    {
        "inputs": [
            {
                "components": [
                    {"internalType": "address", "name": "routerBuy", "type": "address"},
                    {"internalType": "address", "name": "routerSell", "type": "address"},
                    {"internalType": "address", "name": "tokenIn", "type": "address"},
                    {"internalType": "address", "name": "tokenOut", "type": "address"},
                    {"internalType": "uint256", "name": "amountIn", "type": "uint256"},
                    {"internalType": "uint256", "name": "minProfit", "type": "uint256"},
                    {"internalType": "uint256", "name": "deadline", "type": "uint256"}
                ],
                "internalType": "struct ArbitrageExecutor.ArbitrageParams",
                "name": "params",
                "type": "tuple"
            }
        ],
        "name": "executeArbitrage",
        "outputs": [{"internalType": "uint256", "name": "netProfit", "type": "uint256"}],
        "stateMutability": "nonpayable",
        "type": "function"
    },
    {
        "inputs": [
            {
                "components": [
                    {"internalType": "address", "name": "routerBuy", "type": "address"},
                    {"internalType": "address", "name": "routerSell", "type": "address"},
                    {"internalType": "address", "name": "tokenIn", "type": "address"},
                    {"internalType": "address", "name": "tokenOut", "type": "address"},
                    {"internalType": "uint256", "name": "amountIn", "type": "uint256"},
                    {"internalType": "uint256", "name": "minProfit", "type": "uint256"},
                    {"internalType": "uint256", "name": "deadline", "type": "uint256"}
                ],
                "internalType": "struct ArbitrageExecutor.ArbitrageParams",
                "name": "params",
                "type": "tuple"
            }
        ],
        "name": "simulateArbitrage",
        "outputs": [
            {"internalType": "bool", "name": "profitable", "type": "bool"},
            {"internalType": "uint256", "name": "expectedProfit", "type": "uint256"},
            {"internalType": "uint256", "name": "leg1Output", "type": "uint256"},
            {"internalType": "uint256", "name": "leg2Output", "type": "uint256"}
        ],
        "stateMutability": "view",
        "type": "function"
    },
    {"inputs": [], "name": "admin", "outputs": [{"internalType": "address", "name": "", "type": "address"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "treasury", "outputs": [{"internalType": "address", "name": "", "type": "address"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "paused", "outputs": [{"internalType": "bool", "name": "", "type": "bool"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "togglePause", "outputs": [], "stateMutability": "nonpayable", "type": "function"},
    {"inputs": [{"internalType": "address", "name": "router", "type": "address"}, {"internalType": "bool", "name": "status", "type": "bool"}], "name": "setRouterWhitelist", "outputs": [], "stateMutability": "nonpayable", "type": "function"},
    {"inputs": [{"internalType": "address", "name": "token", "type": "address"}, {"internalType": "bool", "name": "status", "type": "bool"}], "name": "setTokenWhitelist", "outputs": [], "stateMutability": "nonpayable", "type": "function"},
    {"inputs": [{"internalType": "address", "name": "executor", "type": "address"}, {"internalType": "bool", "name": "status", "type": "bool"}], "name": "setExecutor", "outputs": [], "stateMutability": "nonpayable", "type": "function"},
    {"inputs": [{"internalType": "address", "name": "_newTreasury", "type": "address"}], "name": "setTreasury", "outputs": [], "stateMutability": "nonpayable", "type": "function"},
    {"inputs": [{"internalType": "address", "name": "router", "type": "address"}], "name": "routerWhitelist", "outputs": [{"internalType": "bool", "name": "", "type": "bool"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"internalType": "address", "name": "token", "type": "address"}], "name": "tokenWhitelist", "outputs": [{"internalType": "bool", "name": "", "type": "bool"}], "stateMutability": "view", "type": "function"}
]

# ============================================================
# MODULE 8: TREASURY SMART CONTRACT ABI
# ============================================================
TREASURY_ABI = [
    {
        "inputs": [{"internalType": "address", "name": "_admin", "type": "address"}],
        "stateMutability": "nonpayable",
        "type": "constructor"
    },
    {
        "inputs": [
            {"internalType": "address", "name": "token", "type": "address"},
            {"internalType": "uint256", "name": "amount", "type": "uint256"}
        ],
        "name": "depositProfit",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function"
    },
    {
        "inputs": [
            {"internalType": "address", "name": "token", "type": "address"},
            {"internalType": "uint256", "name": "amount", "type": "uint256"},
            {"internalType": "address", "name": "recipient", "type": "address"},
            {"internalType": "uint8", "name": "bucket", "type": "uint8"}
        ],
        "name": "withdraw",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function"
    },
    {
        "inputs": [
            {"internalType": "address", "name": "token", "type": "address"},
            {"internalType": "uint256", "name": "amount", "type": "uint256"},
            {"internalType": "address", "name": "recipient", "type": "address"}
        ],
        "name": "emergencyWithdraw",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function"
    },
    {
        "inputs": [{"internalType": "address payable", "name": "recipient", "type": "address"}],
        "name": "emergencyWithdrawETH",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function"
    },
    {
        "inputs": [
            {"internalType": "uint256", "name": "_tradingCapitalBps", "type": "uint256"},
            {"internalType": "uint256", "name": "_reserveBps", "type": "uint256"},
            {"internalType": "uint256", "name": "_revenueBps", "type": "uint256"}
        ],
        "name": "setAllocationBps",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function"
    },
    {
        "inputs": [{"internalType": "address", "name": "_executor", "type": "address"}],
        "name": "setArbitrageExecutor",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function"
    },
    {
        "inputs": [{"internalType": "address", "name": "token", "type": "address"}],
        "name": "getBucketBalances",
        "outputs": [
            {"internalType": "uint256", "name": "tradingCapital", "type": "uint256"},
            {"internalType": "uint256", "name": "gasReserve", "type": "uint256"},
            {"internalType": "uint256", "name": "profitReserve", "type": "uint256"},
            {"internalType": "uint256", "name": "emergencyReserve", "type": "uint256"},
            {"internalType": "uint256", "name": "totalRealizedProfit", "type": "uint256"},
            {"internalType": "uint256", "name": "totalWithdrawn", "type": "uint256"}
        ],
        "stateMutability": "view",
        "type": "function"
    },
    {"inputs": [], "name": "admin", "outputs": [{"internalType": "address", "name": "", "type": "address"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "arbitrageExecutor", "outputs": [{"internalType": "address", "name": "", "type": "address"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "tradingCapitalBps", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "reserveBps", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "revenueBps", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "paused", "outputs": [{"internalType": "bool", "name": "", "type": "bool"}], "stateMutability": "view", "type": "function"}
]


def _load_compiled_artifact(target: str, default_name: str) -> Dict[str, Any]:
    """Load and validate compiled Solidity JSON artifact."""
    if not os.path.isfile(target):
        raise FileNotFoundError(
            f"Compiled artifact not found at {target}. Run: python scripts/compile_contract.py"
        )
    with open(target, "r", encoding="utf-8") as fh:
        data = json.load(fh)

    abi = data.get("abi")
    bytecode = str(data.get("bytecode") or "").strip()
    if not isinstance(abi, list) or len(abi) == 0:
        raise ValueError(f"Invalid compiled artifact at {target}: missing non-empty ABI.")
    if not bytecode or bytecode in ("0x", "0X"):
        raise ValueError(f"Invalid compiled artifact at {target}: missing non-empty bytecode.")
    if not bytecode.startswith("0x"):
        bytecode = f"0x{bytecode}"

    return {
        "contractName": str(data.get("contractName") or default_name),
        "compilerVersion": str(data.get("compilerVersion") or ""),
        "sourceHash": str(data.get("sourceHash") or ""),
        "abi": abi,
        "bytecode": bytecode,
    }


def load_dex_arbitrage_artifact(artifact_path: Optional[str] = None) -> Dict[str, Any]:
    """Load compiled DexArbitrage.sol ABI and bytecode from build/DexArbitrage.json."""
    target = artifact_path or os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "build",
        "DexArbitrage.json",
    )
    return _load_compiled_artifact(target, "DexArbitrage")


def load_v3_adapter_artifact(artifact_path: Optional[str] = None) -> Dict[str, Any]:
    """Load compiled V3ToV2RouterAdapter.sol ABI and bytecode from build/V3ToV2RouterAdapter.json."""
    target = artifact_path or os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "build",
        "V3ToV2RouterAdapter.json",
    )
    if not os.path.isfile(target) and artifact_path is None:
        from scripts.compile_contract import compile_v3_adapter
        return compile_v3_adapter()
    return _load_compiled_artifact(target, "V3ToV2RouterAdapter")
