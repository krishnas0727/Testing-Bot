# ============================================================
# DEX-ONLY ARBITRAGE TERMINAL CONFIGURATION
# 100% Decentralized Web3 & Smart-Contract Trading Engine
# ============================================================

import math
import os
import re
import secrets
from typing import Dict, Any, Optional, List, Tuple

def load_and_sanitize_dotenv(dotenv_path: Optional[str] = None):
    """Load .env file and sanitize empty variables with inline comments.

    Ensures that empty variables with inline comments (e.g. 'PRIVATE_KEY= # comment')
    load as truly empty strings (''), while real values with inline comments
    (e.g. 'RPC_URL=https://... # comment') work properly.
    """
    if dotenv_path is None:
        dotenv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")

    # 1. Standard python-dotenv load
    try:
        from dotenv import load_dotenv
        load_dotenv(dotenv_path=dotenv_path)
    except ImportError:
        pass

    # 2. Direct pure-Python parsing & sanitization directly from .env file
    if os.path.isfile(dotenv_path):
        try:
            with open(dotenv_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip()

                    # Check if empty variable with inline comment: e.g. VAR= # comment
                    if v.startswith("#"):
                        v = ""
                    else:
                        if not ((v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'"))):
                            v = re.split(r'\s+#', v, maxsplit=1)[0].strip()
                            if v.startswith("#"):
                                v = ""
                        else:
                            if (v.startswith('"') and v.endswith('"') and len(v) >= 2) or (v.startswith("'") and v.endswith("'") and len(v) >= 2):
                                v = v[1:-1]
                    v = v.strip()
                    os.environ[k] = v
        except Exception:
            pass

    # 3. Final sweep to catch any variable whose value begins with '#'
    for k, v in list(os.environ.items()):
        if isinstance(v, str) and v.strip().startswith("#"):
            os.environ[k] = ""


load_and_sanitize_dotenv()

# ============================================================
# BASE & DATA DIRECTORIES
# ============================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DATA_DIR = (
    os.environ.get("DATA_DIR")
    or os.path.join(BASE_DIR, "data")
)

os.makedirs(DATA_DIR, exist_ok=True)

DATABASE_NAME = (
    os.environ.get("DATABASE_PATH")
    or os.path.join(DATA_DIR, "trades.db")
)

BACKUP_JSON_PATH = os.path.join(
    DATA_DIR,
    "trades_history_backup.json"
)

AUTO_TRADER_LOCK_PATH = os.getenv(
    "AUTO_TRADER_LOCK_PATH",
    os.path.join(DATA_DIR, "auto_trader.lock")
)


# ============================================================
# DECENTRALIZED EXCHANGES (DEX)
# ============================================================

SUPPORTED_DEXES = [
    # "Uniswap_V2",
    # "SushiSwap_V2",
]


# ============================================================
# BLOCKCHAIN & WEB3 RPC CONFIGURATION
# ============================================================

DEFAULT_CHAIN = os.getenv("DEFAULT_CHAIN", "arbitrum")
CHAIN_ID = int(os.getenv("CHAIN_ID", "42161"))
MULTICALL3_ADDRESS = os.getenv("MULTICALL3_ADDRESS", "0xcA11bde05977b3631167028862bE2a173976CA11")

# Primary and fallback public JSON-RPC endpoints
RPC_URL = os.getenv("RPC_URL", "https://arb1.arbitrum.io/rpc")
ARBITRUM_RPC_URL = os.getenv("ARBITRUM_RPC_URL", RPC_URL if CHAIN_ID == 42161 else "https://arb1.arbitrum.io/rpc").strip()
ARBITRUM_WS_RPC_URL = os.getenv("ARBITRUM_WS_RPC_URL", "").strip()


def resolve_arbitrum_ws_rpc_url(
    http_rpc_url: Optional[str] = None,
    ws_rpc_url: Optional[str] = None,
) -> str:
    """Resolve Arbitrum One WebSocket RPC URL, deriving wss:// from HTTP RPC when ARBITRUM_WS_RPC_URL is unset."""
    explicit_ws = str(
        ws_rpc_url if ws_rpc_url is not None else (os.getenv("ARBITRUM_WS_RPC_URL", "") or globals().get("ARBITRUM_WS_RPC_URL", ""))
    ).strip()
    if explicit_ws:
        if explicit_ws.startswith("https://"):
            return "wss://" + explicit_ws[8:]
        if explicit_ws.startswith("http://"):
            return "ws://" + explicit_ws[7:]
        return explicit_ws

    base_http = str(
        http_rpc_url
        or os.getenv("ARBITRUM_RPC_URL", "").strip()
        or (os.getenv("RPC_URL", "").strip() if CHAIN_ID == 42161 else "")
        or globals().get("ARBITRUM_RPC_URL", "")
        or (RPC_URL if CHAIN_ID == 42161 else "")
        or "https://arb1.arbitrum.io/rpc"
    ).strip()

    if base_http.startswith(("wss://", "ws://")):
        return base_http
    lower_http = base_http.lower()
    if "arb1.arbitrum.io/rpc" in lower_http:
        return "wss://arbitrum-one-rpc.publicnode.com"
    if ".infura.io/v3/" in lower_http:
        scheme_rest = base_http.split("://", 1)[1] if "://" in base_http else base_http
        return "wss://" + scheme_rest.replace("/v3/", "/ws/v3/", 1)
    if base_http.startswith("https://"):
        return "wss://" + base_http[8:]
    if base_http.startswith("http://"):
        return "ws://" + base_http[7:]
    return "wss://arbitrum-one-rpc.publicnode.com"


if not ARBITRUM_WS_RPC_URL:
    ARBITRUM_WS_RPC_URL = resolve_arbitrum_ws_rpc_url()

PUBLIC_RPC_FALLBACKS = {
    8453: [
        "https://mainnet.base.org",
        "https://base.llamarpc.com",
        "https://1rpc.io/base",
        "https://base-rpc.publicnode.com",
        "https://base.drpc.org",
        "https://base.blockpi.network/v1/rpc/public",
    ],
    1: [
        "https://ethereum-rpc.publicnode.com",
        "https://rpc.mevblocker.io",
        "https://eth.merkle.io",
        "https://nodes.mewapi.io/rpc/eth",
        "https://rpc.flashbots.net",
    ],
    42161: [
        "https://arb1.arbitrum.io/rpc",
        "https://arbitrum-one-rpc.publicnode.com",
    ],
    137: [
        "https://polygon-bor-rpc.publicnode.com",
        "https://polygon-rpc.com",
    ],
    11155111: [
        "https://ethereum-sepolia-rpc.publicnode.com",
        "https://rpc.sepolia.org",
    ],
    84532: [
        "https://sepolia.base.org",
        "https://base-sepolia-rpc.publicnode.com",
        "https://base-sepolia.blockpi.network/v1/rpc/public",
        "https://1rpc.io/base-sepolia",
    ],
}


# ============================================================
# MULTI-CHAIN SPECIFICATIONS & REGISTRY
# ============================================================

# Canonical Arbitrum One token & active stablecoin-funded pair definitions
TOKENS: Dict[str, Dict[str, Any]] = {
    "WETH": {"address": "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1", "decimals": 18, "symbol": "WETH"},
    "USDT": {"address": "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9", "decimals": 6, "symbol": "USDT"},
    "USDC": {"address": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831", "decimals": 6, "symbol": "USDC"},
    "USDC.e": {"address": "0xFF970A61A04b1cA14834A43f5dE4533eBDDB5CC8", "decimals": 6, "symbol": "USDC.e"},  # backwards-compat alias only; excluded from PAIRS
    "DAI": {"address": "0xDA10009cBd5D07dd0CeCc66161FC93D7c9000da1", "decimals": 18, "symbol": "DAI"},
    "WBTC": {"address": "0x2f2a2543B76A4166549F7aaB2e75Bef0aefC5B0f", "decimals": 8, "symbol": "WBTC"},
    "ARB": {"address": "0x912CE59144191C1204E64559FE8253a0e49E6548", "decimals": 18, "symbol": "ARB"},
    "GMX": {"address": "0xfc5A1A6EB076a2C7aD06eD22C90d7E710E35ad0a", "decimals": 18, "symbol": "GMX"},
    "PENDLE": {"address": "0x0c880f6761F1af8d9Aa9C466984b80DAb9a8c9e8", "decimals": 18, "symbol": "PENDLE"},
    "MAGIC": {"address": "0x539bdE0d7Dbd336b79148AA742883198BBF60342", "decimals": 18, "symbol": "MAGIC"},
}

PAIRS: Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]] = {
    "WETH/USDC": (TOKENS["WETH"], TOKENS["USDC"]),
    "WETH/USDT": (TOKENS["WETH"], TOKENS["USDT"]),
    "USDC/USDT": (TOKENS["USDC"], TOKENS["USDT"]),
    "ARB/USDC": (TOKENS["ARB"], TOKENS["USDC"]),
    "GMX/USDC": (TOKENS["GMX"], TOKENS["USDC"]),
    "PENDLE/USDC": (TOKENS["PENDLE"], TOKENS["USDC"]),
    "GMX/WETH": (TOKENS["GMX"], TOKENS["WETH"]),
    "PENDLE/WETH": (TOKENS["PENDLE"], TOKENS["WETH"]),
    "MAGIC/WETH": (TOKENS["MAGIC"], TOKENS["WETH"]),
}

CHAIN_REGISTRY: Dict[int, Dict[str, Any]] = {
    8453: {
        "name": "base",
        "label": "Base L2 Mainnet",
        "chain_id": 8453,
        "is_testnet": False,
        "currency": "ETH",
        "explorer": "https://basescan.org",
        "rpc_url": "https://mainnet.base.org",
        "fallbacks": [
            "https://mainnet.base.org",
            "https://base.llamarpc.com",
            "https://1rpc.io/base",
            "https://base-rpc.publicnode.com",
            "https://base.drpc.org",
            "https://base.blockpi.network/v1/rpc/public",
        ],
        "dexes": ["Uniswap_V2", "SushiSwap_V2"],
        "routers": {
            "Uniswap_V2": "0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24",
            "SushiSwap_V2": "0x6BDED42c6DA8FBf0d2bA55B2fa120C5e0c8D7891",
        },
        "factories": {
            "Uniswap_V2": "0x8909Dc15e40173Ff4699343b6eB8132c65e18eC6",
            "SushiSwap_V2": "0x71524b4f93c58fcbf659783284e38825f0622859",
        },
        "tokens": {
            "WETH": {"address": "0x4200000000000000000000000000000000000006", "decimals": 18, "symbol": "WETH"},
            "USDC": {"address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "decimals": 6, "symbol": "USDC"},
            "USDT": {"address": "0xfde4C96c8593536E31F229EA8f37b2ADa2699bb2", "decimals": 6, "symbol": "USDT"},
            "DAI": {"address": "0x50c5725949A6F0c72E6C4a641F24049A917DB0Cb", "decimals": 18, "symbol": "DAI"},
            "USDbC": {"address": "0xd9aAEc86B65D86f6A7B5B1b0c42FFA531710b6CA", "decimals": 6, "symbol": "USDbC"},
        },
        "pairs": ["WETH/USDC", "WETH/USDT", "WETH/DAI"],
        "default_symbol": "WETH/USDC",
        "arbitrage_contract": os.getenv("BASE_ARBITRAGE_CONTRACT", os.getenv("ARBITRAGE_CONTRACT_ADDRESS", ""))
    },
    1: {
        "name": "ethereum",
        "label": "Ethereum Mainnet",
        "chain_id": 1,
        "is_testnet": False,
        "currency": "ETH",
        "explorer": "https://etherscan.io",
        "rpc_url": "https://ethereum-rpc.publicnode.com",
        "fallbacks": [
            "https://ethereum-rpc.publicnode.com",
            "https://rpc.mevblocker.io",
            "https://eth.merkle.io",
            "https://nodes.mewapi.io/rpc/eth",
            "https://rpc.flashbots.net",
        ],
        "dexes": ["Uniswap_V2", "SushiSwap_V2"],
        "routers": {
            "Uniswap_V2": "0x7a250d5630B4cF539739dF2C5dAcb4c659F2488D",
            "SushiSwap_V2": "0xd9e1cE17f2641f24aE83637ab66a2cca9C378B9F",
        },
        "factories": {
            "Uniswap_V2": "0x5C69bEe701ef814a2B6a3EDD4B1652CB9cc5aA6f",
            "SushiSwap_V2": "0xC0AEe478e3658e2610c5F7A4A2E1777cE9e4f2Ac",
        },
        "tokens": {
            "WETH": {"address": "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2", "decimals": 18, "symbol": "WETH"},
            "USDT": {"address": "0xdAC17F958D2ee523a2206206994597C13D831ec7", "decimals": 6, "symbol": "USDT"},
            "USDC": {"address": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", "decimals": 6, "symbol": "USDC"},
            "WBTC": {"address": "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599", "decimals": 8, "symbol": "WBTC"},
            "DAI": {"address": "0x6B175474E89094C44Da98b954EedeAC495271d0F", "decimals": 18, "symbol": "DAI"},
        },
        "pairs": ["WETH/USDT", "WETH/USDC", "WETH/DAI"],
        "default_symbol": "WETH/USDT",
        "arbitrage_contract": os.getenv("ETHEREUM_ARBITRAGE_CONTRACT", os.getenv("ETH_ARBITRAGE_CONTRACT", os.getenv("ARBITRAGE_CONTRACT_ADDRESS", "")))
    },
    42161: {
        "name": "arbitrum",
        "label": "Arbitrum One",
        "chain_id": 42161,
        "is_testnet": False,
        "currency": "ETH",
        "explorer": "https://arbiscan.io",
        "rpc_url": "https://arb1.arbitrum.io/rpc",
        "fallbacks": [
            "https://arb1.arbitrum.io/rpc",
            "https://arbitrum-one-rpc.publicnode.com",
        ],
        "dexes": [
            # "Uniswap_V2",
            # "SushiSwap_V2",
            # "PancakeSwap_V2",
            "PancakeSwap_V3",
            "Uniswap_V3",
            "Camelot_V3",
            # "SushiSwap_V3",
            # "Swapr_V2",
            # "ZyberSwap_V2",
            # "Arbswap_V2",
            # "ArbiDex_V2",
            # "Elk_V2",
            # "OreoSwap_V2",
            # "DeltaSwap_V2",
        ],
        "routers": {
            "Uniswap_V2": "0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24",
            "SushiSwap_V2": "0x1b02dA8Cb0d097eB8D57A175b88c7D8b47997506",
            "PancakeSwap_V2": "0x8cFe327CEc66d1C090Dd72bd0FF11d690C33a2Eb",
            "PancakeSwap_V3": os.getenv("PANCAKESWAP_V3_ADAPTER_ADDRESS", os.getenv("ARB_PANCAKESWAP_V3_ADAPTER", "")) or "0x1b81D678ffb9C0263b24A97847620C99d213eB14",
            "Uniswap_V3": os.getenv("UNISWAP_V3_ADAPTER_ADDRESS", os.getenv("ARB_UNISWAP_V3_ADAPTER", "")) or "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45",
            "Camelot_V3": os.getenv("CAMELOT_V3_ADAPTER_ADDRESS", os.getenv("ARB_CAMELOT_V3_ADAPTER", "")) or "0x1F721E2E82F6676FCE4eA07A5958cF098D339e18",
            "SushiSwap_V3": "0xf2614A233c7C3e7f08b1F887Ba133a13f1eb2c55",
            "Swapr_V2": "0x530476d5583724A89c8841eB6Da76E7Af4C0F17E",
            "ZyberSwap_V2": "0x16e71B13fE6079B4312063F7E81F76d165Ad32Ad",
            "Arbswap_V2": "0xD01319f4b65b79124549dE409D36F25e04B3e551",
            "ArbiDex_V2": "0x7238FB45146BD8FcB2c463Dc119A53494be57Aac",
            "Elk_V2": "0x0A2e5A3Dc2f74E5Bfaf0Bf90685A5A899f379Cb0",
            "OreoSwap_V2": "0x38eEd6a71A4ddA9d7f776946e3cfa4ec43781AE6",
            "DeltaSwap_V2": "0x5FbE219e88f6c6F214Ce6f5B1fcAa0294F31aE1b",
        },
        "v3_protocols": {
            "PancakeSwap_V3": {
                "quoter_v2": "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997",
                "swap_router": "0x1b81D678ffb9C0263b24A97847620C99d213eB14",
                "factory": "0x0BFbCF9fa4f9C56B0F40a671Ad40E0805A091865",
                "fee_tiers": [100, 500, 3000],
                "reserve_fee_tiers": [100, 500, 2500, 3000, 10000],
                "max_fee_tier_bps": 10000,
                "uses_deadline": True,
                "adapter_env": "PANCAKESWAP_V3_ADAPTER_ADDRESS",
                "adapter_address": os.getenv("PANCAKESWAP_V3_ADAPTER_ADDRESS", os.getenv("ARB_PANCAKESWAP_V3_ADAPTER", "")),
            },
            "Uniswap_V3": {
                "quoter_v2": "0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
                "swap_router": "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45",
                "factory": "0x1F98431c8aD98523631AE4a59f267346ea31F984",
                "fee_tiers": [100, 500, 3000],
                "uses_deadline": False,
                "adapter_env": "UNISWAP_V3_ADAPTER_ADDRESS",
                "adapter_address": os.getenv("UNISWAP_V3_ADAPTER_ADDRESS", os.getenv("ARB_UNISWAP_V3_ADAPTER", "")),
            },
            "Camelot_V3": {
                "protocol_type": "algebra",
                "is_dynamic_fee": True,
                "fee_label": "V3 DYNAMIC",
                "quoter_v2": "0x0Fc73040b26E9bC8514fA028D998E73A254Fa76E",
                "swap_router": "0x1F721E2E82F6676FCE4eA07A5958cF098D339e18",
                "factory": "0x1a3c9B1d2F0529D97f2afC5136Cc23e58f1FD35B",
                "fee_tiers": [0],
                "default_fee_bps": 300,
                "uses_deadline": True,
                "adapter_env": "CAMELOT_V3_ADAPTER_ADDRESS",
                "adapter_address": os.getenv("CAMELOT_V3_ADAPTER_ADDRESS", os.getenv("ARB_CAMELOT_V3_ADAPTER", "")),
            },
            "SushiSwap_V3": {
                "quoter_v2": "0x8516944e89f296eb6473d79aed1ba12088016c9e",
                "swap_router": "0xf2614A233c7C3e7f08b1F887Ba133a13f1eb2c55",
                "factory": "0x1af415a1EbA07a4986a52B6f2e7dE7003D82231e",
                "fee_tiers": [100, 500, 3000],
                "uses_deadline": True,
                "adapter_env": "SUSHISWAP_V3_ADAPTER_ADDRESS",
                "adapter_address": "",
            },
        },
        "v2_protocols": {
            "PancakeSwap_V2": {
                "factory": "0x02a84c1b3BBD7401a5f7fa98a384EBC70bB5749E",
                "router": "0x8cFe327CEc66d1C090Dd72bd0FF11d690C33a2Eb",
                "fee_bps": 25,
                "fee_pct": 0.25,
            },
        },
        "factories": {
            "Uniswap_V2": "0xf1D7CC64Fb4452F05c498126312eBE29f30Fbcf9",
            "SushiSwap_V2": "0xc35DADB65012eC5796536bD9864eD8773aBc74C4",
            "PancakeSwap_V2": "0x02a84c1b3BBD7401a5f7fa98a384EBC70bB5749E",
            "Camelot_V3": "0x1a3c9B1d2F0529D97f2afC5136Cc23e58f1FD35B",
            "SushiSwap_V3": "0x1af415a1EbA07a4986a52B6f2e7dE7003D82231e",
            "Swapr_V2": "0x359F20Ad0F42D75a5077e65F30274cABe6f4F01a",
            "ZyberSwap_V2": "0xaC2ee06A14c52570Ef3B9812Ed240BCe359772e7",
            "Arbswap_V2": "0xd394E9CC20f43d2651293756F8D320668E850F1b",
            "ArbiDex_V2": "0x1C6E968f2E6c9DEC61DB874E28589fd5CE3E1f2c",
            "Elk_V2": "0xA59B2044EAFD15ee4deF138D410d764c9023E1F0",
            "OreoSwap_V2": "0x20fAfD2B0Ba599416D75Eb54f48cda9812964f46",
            "DeltaSwap_V2": "0xCb85E1222f715a81b8edaeB73b28182fa37cffA8",
        },
        "tokens": TOKENS,
        "pairs": list(PAIRS.keys()),
        "supported_pairs": list(PAIRS.keys()),
        "default_symbol": "WETH/USDT",
        "arbitrage_contract": os.getenv("ARBITRUM_ARBITRAGE_CONTRACT", os.getenv("ARB_ARBITRAGE_CONTRACT", os.getenv("ARBITRAGE_CONTRACT_ADDRESS", "")))
    },
    137: {
        "name": "polygon",
        "label": "Polygon (PoS)",
        "chain_id": 137,
        "is_testnet": False,
        "currency": "POL",
        "explorer": "https://polygonscan.com",
        "rpc_url": "https://polygon-bor-rpc.publicnode.com",
        "fallbacks": [
            "https://polygon-bor-rpc.publicnode.com",
            "https://polygon-rpc.com",
        ],
        "dexes": ["Uniswap_V2", "SushiSwap_V2"],
        "routers": {
            "Uniswap_V2": "0xa5E0829CaCEd8fFDD4De3c43696c57F7D7A678ff",
            "SushiSwap_V2": "0x1b02dA8Cb0d097eB8D57A175b88c7D8b47997506",
        },
        "factories": {
            "Uniswap_V2": "0x5757371414417b8C6CAad45bAeF941aBc7d3Ab32",
            "SushiSwap_V2": "0xc35DADB65012eC5796536bD9864eD8773aBc74C4",
        },
        "tokens": {
            "WETH": {"address": "0x7ceB23fD6bC0adD59E62ac25578270cFf1b9f619", "decimals": 18, "symbol": "WETH"},
            "USDT": {"address": "0xc2132D05D31c914a87C6611C10748AEb04B58e8F", "decimals": 6, "symbol": "USDT"},
            "USDC": {"address": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359", "decimals": 6, "symbol": "USDC"},
        },
        "pairs": ["WETH/USDT", "WETH/USDC"],
        "default_symbol": "WETH/USDT",
        "arbitrage_contract": os.getenv("POLYGON_ARBITRAGE_CONTRACT", os.getenv("ARBITRAGE_CONTRACT_ADDRESS", ""))
    },
    11155111: {
        "name": "sepolia",
        "label": "Sepolia Testnet (SepoliaETH)",
        "chain_id": 11155111,
        "is_testnet": True,
        "currency": "SepoliaETH",
        "explorer": "https://sepolia.etherscan.io",
        "rpc_url": "https://ethereum-sepolia-rpc.publicnode.com",
        "fallbacks": [
            "https://ethereum-sepolia-rpc.publicnode.com",
            "https://rpc.sepolia.org",
            "https://rpc2.sepolia.org",
        ],
        "dexes": ["Uniswap_V2", "SushiSwap_V2"],
        "routers": {
            "Uniswap_V2": "0xC532a74256D3Db42D0Bf7a0400fEFDbad7694008",
            "SushiSwap_V2": "0xeaBcE3E74EF41FB40024a21Cc2ee2F5dDc615791",
        },
        "factories": {
            "Uniswap_V2": "0x7E0987E5b3a30e3f2828572Bb659A548460a3003",
            "SushiSwap_V2": "0x734583F62bB6acE3c9bA9Bd5a53143CA2CE8c55a",
        },
        "tokens": {
            "WETH": {"address": "0x7b79995e5f793A07Bc00c21412e50Ecae098E7f9", "decimals": 18, "symbol": "WETH"},
            "USDT": {"address": "0xd077A400968890Eacc75cdc901F0356c943e4fDb", "decimals": 6, "symbol": "USDT"},
            "USDC": {"address": "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238", "decimals": 6, "symbol": "USDC"},
        },
        "pairs": ["WETH/USDC", "WETH/USDT"],
        "default_symbol": "WETH/USDC",
        "arbitrage_contract": os.getenv("SEPOLIA_ARBITRAGE_CONTRACT", os.getenv("ARBITRAGE_CONTRACT_ADDRESS", ""))
    },
    84532: {
        "name": "base_sepolia",
        "label": "Base Sepolia Testnet (ETH)",
        "chain_id": 84532,
        "is_testnet": True,
        "currency": "ETH",
        "explorer": "https://sepolia.basescan.org",
        "rpc_url": "https://sepolia.base.org",
        "fallbacks": [
            "https://sepolia.base.org",
            "https://base-sepolia-rpc.publicnode.com",
            "https://base-sepolia.blockpi.network/v1/rpc/public",
            "https://1rpc.io/base-sepolia",
        ],
        "dexes": ["Uniswap_V2"],
        "routers": {
            "Uniswap_V2": "0x1662C4Ca803B6d5d42C85d552318b7625038923d",
        },
        "factories": {
            "Uniswap_V2": "0xF62c03E08ada871A0bEb309762E260a7a6a880E6",
        },
        "tokens": {
            "WETH": {"address": "0x4200000000000000000000000000000000000006", "decimals": 18, "symbol": "WETH"},
            "USDC": {"address": "0x036CbD53842c5426634e7929541eC2318f3dCF7e", "decimals": 6, "symbol": "USDC"},
            "USDT": {"address": "0x0a1e4ff477ff2099307c87c06eb73cbeec0678eb", "decimals": 6, "symbol": "USDT"},
        },
        "pairs": ["WETH/USDC", "WETH/USDT"],
        "default_symbol": "WETH/USDC",
        "arbitrage_contract": os.getenv("BASE_SEPOLIA_ARBITRAGE_CONTRACT", os.getenv("ARBITRAGE_CONTRACT_ADDRESS", ""))
    }
}


# ============================================================
# PROTOCOL SMART CONTRACT ADDRESSES (ACTIVE CHAIN)
# ============================================================

_active_chain_info = CHAIN_REGISTRY.get(CHAIN_ID, CHAIN_REGISTRY[42161])

DEX_ROUTERS: Dict[str, str] = _active_chain_info["routers"]
DEX_FACTORIES: Dict[str, str] = _active_chain_info["factories"]
TOKEN_REGISTRY: Dict[str, Dict[str, Any]] = _active_chain_info["tokens"]
ARBITRAGE_CONTRACT_ADDRESS: str = os.getenv("ARBITRAGE_CONTRACT_ADDRESS") or _active_chain_info.get("arbitrage_contract", "")
SUPPORTED_DEXES = list(_active_chain_info.get("dexes", ["Uniswap_V2", "SushiSwap_V2"]))


def set_active_chain(chain_id: int) -> Dict[str, Any]:
    """Switch active blockchain configuration dynamically across the application."""
    global CHAIN_ID, DEFAULT_CHAIN, RPC_URL, DEX_ROUTERS, DEX_FACTORIES, TOKEN_REGISTRY, _active_chain_info, SYMBOL, ARBITRAGE_CONTRACT_ADDRESS, SUPPORTED_DEXES
    if chain_id not in CHAIN_REGISTRY:
        raise ValueError(f"Unsupported chain ID: {chain_id}")
    _active_chain_info = CHAIN_REGISTRY[chain_id]
    CHAIN_ID = chain_id
    DEFAULT_CHAIN = _active_chain_info["name"]
    RPC_URL = _active_chain_info["rpc_url"]
    DEX_ROUTERS = _active_chain_info["routers"]
    DEX_FACTORIES = _active_chain_info["factories"]
    TOKEN_REGISTRY = _active_chain_info["tokens"]
    ARBITRAGE_CONTRACT_ADDRESS = os.getenv("ARBITRAGE_CONTRACT_ADDRESS") or _active_chain_info.get("arbitrage_contract", "")
    SUPPORTED_DEXES = list(_active_chain_info.get("dexes", ["Uniswap_V2", "SushiSwap_V2"]))
    SYMBOL = _active_chain_info.get("default_symbol", "WETH/USDC" if chain_id in (8453, 84532, 11155111) else "WETH/USDT")

    # Invalidate decimals and gas cache
    try:
        import dex_engine
        dex_engine._token_decimals_cache.clear()
        dex_engine._last_known_gas_wei = dex_engine._default_gas_wei()
        dex_engine._last_gas_fetch_time = 0.0
    except Exception:
        pass

    return _active_chain_info


def is_chain_testnet(chain_id: Optional[int] = None) -> bool:
    """Return True if the chain (passed or active) is a testnet."""
    cid = chain_id if chain_id is not None else CHAIN_ID
    return bool(CHAIN_REGISTRY.get(cid, {}).get("is_testnet", False))


# Default trading pair
SYMBOL = os.getenv("TRADING_SYMBOL", _active_chain_info.get("default_symbol", "WETH/USDT"))


# ============================================================
# NON-CUSTODIAL WALLET & ARBITRAGE CONTRACT
# ============================================================

WALLET_ADDRESS = os.getenv("WALLET_ADDRESS", "")
PRIVATE_KEY = os.getenv("PRIVATE_KEY", "")
ARBITRAGE_CONTRACT_ADDRESS = os.getenv("ARBITRAGE_CONTRACT_ADDRESS", "")
TREASURY_CONTRACT_ADDRESS = os.getenv("TREASURY_CONTRACT_ADDRESS", "")


# ============================================================
# TRADING MODE & SAFETY SWITCHES
# ============================================================

# MOCK | TESTNET | LIVE
TRADING_MODE = os.getenv("TRADING_MODE", "MOCK").upper()

# Auto-trading background engine (safe default: False)
AUTO_TRADE_ENABLED = os.getenv("AUTO_TRADE_ENABLED", "false").lower() == "true"

# Live execution arm switch
LIVE_TRADING_ARMED = os.getenv("LIVE_TRADING_ARMED", "false").lower() == "true"   # FIXED: was default "true"

# Emergency kill switch (fail-closed default: True unless explicitly disabled in .env)
EMERGENCY_STOP = os.getenv("EMERGENCY_STOP", "true").lower() != "false"


# ============================================================
# TRADE SIZING & NOTIONAL LIMITS (IN USDT)
# ============================================================

DEFAULT_TRADE_AMOUNT = float(os.getenv("DEFAULT_TRADE_AMOUNT", "5.0"))
MIN_TRADE_AMOUNT = float(os.getenv("MIN_TRADE_AMOUNT", "0.0001"))
MAX_TRADE_SIZE_USD = float(os.getenv("MAX_TRADE_SIZE_USD", os.getenv("MAX_TRADE_AMOUNT", "500.0")))
MAX_TRADE_AMOUNT = MAX_TRADE_SIZE_USD


# ============================================================
# PROFIT, GAS, SLIPPAGE & LIQUIDITY GATES
# ============================================================

# Minimum net profit in USDT required after gas & protocol fees (calibrated for Arbitrum / L2 sub-cent gas fees)
MIN_PROFIT_USDT = float(os.getenv("MIN_PROFIT_USDT", "0.0003"))
MINIMUM_NET_PROFIT = MIN_PROFIT_USDT

# Low-fee V3 pool priority & high-fee V2 pool gating
LOW_FEE_V3_TIERS = (100, 500)
HIGH_FEE_V2_DEXES = frozenset({"ZyberSwap_V2", "DeltaSwap_V2", "Arbswap_V2", "Swapr_V2"})
HIGH_FEE_V2_MIN_SPREAD_PCT = float(os.getenv("HIGH_FEE_V2_MIN_SPREAD_PCT", "1.20"))
ARBITRUM_GAS_BUFFER_MULT = float(os.getenv("ARBITRUM_GAS_BUFFER_MULT", "1.15"))
ARBITRUM_L1_FEE_USD = float(os.getenv("ARBITRUM_L1_FEE_USD", "0.001"))

# Minimum net profit margin in percentage
MIN_PROFIT_PERCENT = float(os.getenv("MIN_PROFIT_PERCENT", "0.005"))

# Target Arbitrage Opportunity Spread (in percentage, default 1.50% = profitable DEX spread)
# Models active market dislocation between Uniswap V2 and SushiSwap V2
ARBITRAGE_SPREAD_TARGET_PCT = float(os.getenv("ARBITRAGE_SPREAD_TARGET_PCT", "1.50"))

# DEX protocol swap fee (0.30% each for Uniswap V2 & SushiSwap V2)
# Fee Percentage: 0.30% (used in UI displays and percentage calculations)
DEX_PROTOCOL_FEE_PCT = 0.30
# Decimal Fee Fraction: 0.30% = 0.003 (used in multiplication formulas: $5 * 0.003 = $0.015 per swap)
DEX_PROTOCOL_FEE_FRACTION = 0.003

# Maximum slippage tolerance (0.50%)
SLIPPAGE_ENABLED = True
SLIPPAGE_PCT = float(os.getenv("SLIPPAGE_PCT", "0.50"))
MOCK_MAX_REALISTIC_SPREAD_PCT = float(os.getenv("MOCK_MAX_REALISTIC_SPREAD_PCT", "10.0"))

# Maximum allowable price impact against pool reserves (1.00%)
MAX_PRICE_IMPACT_PCT = float(os.getenv("MAX_PRICE_IMPACT_PCT", "1.00"))

# Maximum realistic DEX-to-DEX spread percentage on blue-chip pairs in LIVE mode (5.0%)
MAX_REALISTIC_SPREAD_PCT = float(os.getenv("MAX_REALISTIC_SPREAD_PCT", "5.0"))

# Maximum acceptable V3 pool fee tier in basis points (3000 = 0.30%, rejects 1.0%/1.5% distorted pools)
MAX_V3_FEE_TIER_BPS = int(os.getenv("MAX_V3_FEE_TIER_BPS", "3000"))

# Gas price ceiling in Gwei
MAX_GAS_PRICE_GWEI = float(os.getenv("MAX_GAS_PRICE_GWEI", "50.0"))   # set ~1-5 in .env for Base / L2


def get_max_gas_price_gwei(user_settings: Optional[Dict[str, Any]] = None) -> float:
    """Return effective max gas price ceiling (Gwei), honoring finite positive user overrides."""
    if isinstance(user_settings, dict) and user_settings.get("max_gas_price_gwei") is not None:
        try:
            user_val = float(user_settings["max_gas_price_gwei"])
            if math.isfinite(user_val) and user_val > 0:
                return user_val
        except (TypeError, ValueError):
            pass
    return float(MAX_GAS_PRICE_GWEI)

# Estimated gas units for 2-hop atomic smart contract swap
ESTIMATED_GAS_UNITS = int(os.getenv("ESTIMATED_GAS_UNITS", "250000"))

# Stop trading if daily net loss exceeds this threshold
MAX_DAILY_LOSS_USDT = float(os.getenv("MAX_DAILY_LOSS_USDT", "10.00"))


# ============================================================
# TIMING & EXECUTION SAFETY
# ============================================================

AUTO_TRADE_COOLDOWN = int(os.getenv("AUTO_TRADE_COOLDOWN", "10"))
REFRESH_INTERVAL = float(os.getenv("REFRESH_INTERVAL", "1.5"))
REQUEST_TIMEOUT_MS = int(os.getenv("REQUEST_TIMEOUT_MS", "15000"))
MAX_QUOTE_AGE_MS = int(os.getenv("MAX_QUOTE_AGE_MS", "5000"))
ON_CHAIN_STREAM_ENABLED = os.getenv("ON_CHAIN_STREAM_ENABLED", "true").lower() == "true"


# ============================================================
# LIVE EXECUTION (live_executor.py)
# ============================================================

# Optional dedicated RPC just for sending/reading the trade tx (e.g. Base Flashblocks: https://mainnet-preconf.base.org)
LIVE_EXEC_RPC_URL = os.getenv("LIVE_EXEC_RPC_URL", "")
# Required net profit AFTER gas, in stable units. Enforced on-chain via minProfit.
LIVE_MIN_NET_PROFIT_USDT = float(os.getenv("LIVE_MIN_NET_PROFIT_USDT", "0.0003"))
# Dynamic trade-size profit margin percentage (default 0.003% = 0.00003 of notional; floor is LIVE_MIN_NET_PROFIT_USDT)
MIN_NET_PROFIT_PCT = float(os.getenv("MIN_NET_PROFIT_PCT", "0.003"))


def get_min_net_profit_pct(user_settings: Optional[Dict[str, Any]] = None) -> float:
    """Return effective minimum net profit percentage of trade size, honoring user override."""
    if isinstance(user_settings, dict):
        for key in ("min_net_profit_pct", "min_profit_pct"):
            val = user_settings.get(key)
            if val is not None:
                try:
                    parsed = float(val)
                    if math.isfinite(parsed) and parsed >= 0.0:
                        return parsed
                except (TypeError, ValueError):
                    pass
    return float(MIN_NET_PROFIT_PCT)


def compute_required_net_profit_usdt(
    trade_amount_usdt: float,
    *,
    user_settings: Optional[Dict[str, Any]] = None,
    trading_mode: Optional[str] = None,
    min_profit_pct: Optional[float] = None,
) -> float:
    """Return dynamic minimum net profit (USDT): max(LIVE_MIN_NET_PROFIT_USDT, trade_amount * (MIN_NET_PROFIT_PCT / 100))."""
    amt = max(0.0, float(trade_amount_usdt or 0.0))
    eff_mode = str(
        trading_mode
        or ((user_settings or {}).get("trading_mode") if isinstance(user_settings, dict) else "")
        or TRADING_MODE
        or "MOCK"
    ).upper()
    pct = float(min_profit_pct) if min_profit_pct is not None else get_min_net_profit_pct(user_settings)
    if eff_mode in ("LIVE", "TESTNET"):
        abs_floor = max(float(LIVE_MIN_NET_PROFIT_USDT), float(MIN_PROFIT_USDT))
    else:
        abs_floor = float(MIN_PROFIT_USDT)
    if isinstance(user_settings, dict) and user_settings.get("min_profit") is not None:
        try:
            u_min = float(user_settings["min_profit"])
            if math.isfinite(u_min) and u_min >= 0.0:
                abs_floor = max(abs_floor, u_min) if eff_mode in ("LIVE", "TESTNET") else u_min
        except (TypeError, ValueError):
            pass
    scaled_margin = amt * (max(0.0, pct) / 100.0)
    return round(max(abs_floor, scaled_margin), 6)


# Minimum pool liquidity (USD TVL) required on both buy and sell pools to avoid illiquid traps
MIN_POOL_LIQUIDITY_USD = float(os.getenv("MIN_POOL_LIQUIDITY_USD", "5000.0"))


# Low-Fee V3 Pools Only: when enabled on V3-capable chains (e.g. Arbitrum 42161), exclude high-fee *_V2 DEXes from routes
LOW_FEE_V3_ONLY = os.getenv("LOW_FEE_V3_ONLY", "true").strip().lower() in ("1", "true", "yes", "on")


def get_low_fee_v3_only(user_settings: Optional[Dict[str, Any]] = None) -> bool:
    """Return True when scanner/auto-trader should restrict candidate routes to low-fee V3 DEXes."""
    if isinstance(user_settings, dict) and user_settings.get("low_fee_v3_only") is not None:
        raw = user_settings["low_fee_v3_only"]
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return bool(raw)
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    return bool(LOW_FEE_V3_ONLY)


def is_v2_dex_name(dex_name: str, quote: Optional[Dict[str, Any]] = None, chain_id: Optional[int] = None) -> bool:
    """Return True when dex_name is a V2 DEX (e.g. *_V2) rather than a configured V3 protocol."""
    d_str = str(dex_name or "").strip()
    if not d_str:
        return False
    if d_str.upper().endswith("_V2"):
        return True
    if isinstance(quote, dict) and quote.get("is_v3"):
        return False
    return not is_v3_dex(d_str, chain_id=chain_id)


def get_min_pool_liquidity_usd(user_settings: Optional[Dict[str, Any]] = None) -> float:
    """Return effective minimum pool liquidity in USD TVL, honoring user override."""
    if isinstance(user_settings, dict) and user_settings.get("min_pool_liquidity_usd") is not None:
        try:
            parsed = float(user_settings["min_pool_liquidity_usd"])
            if math.isfinite(parsed) and parsed >= 0.0:
                return parsed
        except (TypeError, ValueError):
            pass
    return float(MIN_POOL_LIQUIDITY_USD)
LIVE_GAS_SAFETY_MULT = float(os.getenv("LIVE_GAS_SAFETY_MULT", "1.5"))
LIVE_GAS_LIMIT_BUFFER = float(os.getenv("LIVE_GAS_LIMIT_BUFFER", "1.3"))
LIVE_MAX_PRIORITY_GWEI = float(os.getenv("LIVE_MAX_PRIORITY_GWEI", "0.05"))
ARBITRUM_PRIORITY_FEE_GWEI = float(os.getenv("ARBITRUM_PRIORITY_FEE_GWEI", "0.005"))
LIVE_L1_FEE_USD = float(os.getenv("LIVE_L1_FEE_USD", "0.015"))  # L1 calldata fee estimate for rollups (Arbitrum/Base)
LIVE_DEADLINE_SEC = int(os.getenv("LIVE_DEADLINE_SEC", "20"))
LIVE_RECEIPT_TIMEOUT_SEC = float(os.getenv("LIVE_RECEIPT_TIMEOUT_SEC", "3.0"))
LIVE_RECEIPT_POLL_SEC = float(os.getenv("LIVE_RECEIPT_POLL_SEC", "0.15"))
MIN_ETH_GAS_RESERVE = float(os.getenv("MIN_ETH_GAS_RESERVE", "0.0015"))


def get_arbitrum_priority_fee_wei(chain_id: Optional[int] = None) -> int:
    """Return configured Arbitrum One PGA priority fee (wei), defaulting to 0.005 Gwei."""
    cid = int(chain_id if chain_id is not None else CHAIN_ID)
    if cid != 42161:
        return 1_000_000
    raw_val = os.getenv("ARBITRUM_PRIORITY_FEE_GWEI", "")
    try:
        gwei = float(raw_val) if raw_val.strip() else float(globals().get("ARBITRUM_PRIORITY_FEE_GWEI", 0.005))
    except (TypeError, ValueError):
        gwei = 0.005
    if not math.isfinite(gwei) or gwei <= 0:
        gwei = 0.005
    max_tip_gwei = float(globals().get("LIVE_MAX_PRIORITY_GWEI", 0.05) or 0.05)
    gwei = min(gwei, max(max_tip_gwei, gwei))
    return max(1, int(round(gwei * 1e9)))


# ============================================================
# ATOMIC FLASHLOAN ARBITRAGE ADAPTER
# ============================================================

DEX_FLASHLOAN_ENABLED = os.getenv("DEX_FLASHLOAN_ENABLED", "false").lower() == "true"
DEX_FLASHLOAN_PROVIDER = os.getenv("DEX_FLASHLOAN_PROVIDER", "aave_v3")
DEX_FLASHLOAN_FEE_PCT = 0.05


# ============================================================
# FLASK WEB SERVER CONFIGURATION
# ============================================================

HOST = os.getenv("HOST", "127.0.0.1")
PORT = int(os.getenv("PORT", "5000"))
DEBUG = os.getenv("DEBUG", "false").lower() == "true"
API_AUTH_TOKEN = os.getenv("API_AUTH_TOKEN", "").strip()

def is_production_mode() -> bool:
    env = os.getenv("ENVIRONMENT", "").strip().lower()
    flask_env = os.getenv("FLASK_ENV", "").strip().lower()
    return env == "production" or flask_env == "production"

IS_PRODUCTION = is_production_mode()

def _validate_and_load_secret_key() -> str:
    secret = os.getenv("SECRET_KEY", "").strip()
    placeholder_secrets = {
        "change-this-in-production", "secret", "default", "secret_key",
        "secretkey", "12345678", "password", "supersecret", "admin"
    }
    if IS_PRODUCTION:
        if not secret or len(secret) < 32 or secret.lower() in placeholder_secrets:
            raise RuntimeError(
                "CRITICAL SECURITY CONFIGURATION ERROR: Running in production with missing, "
                "weak, or placeholder SECRET_KEY. You must configure a secure, random SECRET_KEY "
                "of at least 32 characters in environment variables."
            )
        return secret
    if not secret:
        # Persist dev-only fallback secret under data/ so dev restarts don't invalidate open browser CSRF tokens
        dev_secret_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", ".dev_secret_key")
        try:
            if os.path.exists(dev_secret_path):
                with open(dev_secret_path, "r", encoding="utf-8") as f:
                    cached = f.read().strip()
                if len(cached) >= 32 and cached.lower() not in placeholder_secrets:
                    return cached
            secret = secrets.token_hex(32)
            os.makedirs(os.path.dirname(dev_secret_path), exist_ok=True)
            with open(dev_secret_path, "w", encoding="utf-8") as f:
                f.write(secret)
        except Exception:
            secret = secrets.token_hex(32)
    return secret

SECRET_KEY = _validate_and_load_secret_key()
SESSION_COOKIE_NAME = "session_id"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = IS_PRODUCTION
TRUSTED_PROXIES = [p.strip() for p in os.getenv("TRUSTED_PROXIES", "").split(",") if p.strip()]

# Explicit Allowed Origins Whitelist (Never uses request.host_url or Host headers)
_raw_origins = os.getenv(
    "ALLOWED_ORIGINS",
    "https://testingcryptobot.duckdns.org,http://testingcryptobot.duckdns.org,http://localhost:5000,http://127.0.0.1:5000",
).split(",")
ALLOWED_ORIGINS = {o.strip().rstrip("/") for o in _raw_origins if o.strip()}

ALLOW_REGISTRATION = os.getenv("ALLOW_REGISTRATION", "false").strip().lower() in ("1", "true", "yes", "on")
AUTH_MAX_LOGIN_ATTEMPTS_PER_IP = int(os.getenv("AUTH_MAX_LOGIN_ATTEMPTS_PER_IP", "20"))
AUTH_MAX_LOGIN_ATTEMPTS_PER_USER_IP = int(os.getenv("AUTH_MAX_LOGIN_ATTEMPTS_PER_USER_IP", "5"))
AUTH_MAX_REGISTRATION_ATTEMPTS_PER_IP = int(os.getenv("AUTH_MAX_REGISTRATION_ATTEMPTS_PER_IP", "3"))
AUTH_LOGIN_WINDOW_SECONDS = int(os.getenv("AUTH_LOGIN_WINDOW_SECONDS", "900"))
AUTH_REGISTRATION_WINDOW_SECONDS = int(os.getenv("AUTH_REGISTRATION_WINDOW_SECONDS", "3600"))



# ============================================================
# CONFIG VALIDATION
# ============================================================

def is_valid_ethereum_address(address: Any) -> bool:
    """Check if address is a valid 42-character 0x hex EVM address."""
    if not isinstance(address, str):
        return False
    clean = address.strip()
    if len(clean) != 42 or not clean.startswith("0x"):
        return False
    try:
        val = int(clean[2:], 16)
        if val == 0:
            return False
        return True
    except ValueError:
        return False


def to_checksum_address(address: Any) -> str:
    """Normalize a non-empty valid EVM address to EIP-55 checksum form."""
    clean = str(address or "").strip() if address is not None else ""
    if not clean or not is_valid_ethereum_address(clean):
        return clean
    try:
        from web3 import Web3
        return Web3.to_checksum_address(clean.lower())
    except Exception:
        return clean


def _normalize_all_configured_checksums() -> None:
    """Ensure all configured addresses in CHAIN_REGISTRY and env globals are EIP-55 checksummed."""
    global WALLET_ADDRESS, ARBITRAGE_CONTRACT_ADDRESS, TREASURY_CONTRACT_ADDRESS
    WALLET_ADDRESS = to_checksum_address(WALLET_ADDRESS)
    ARBITRAGE_CONTRACT_ADDRESS = to_checksum_address(ARBITRAGE_CONTRACT_ADDRESS)
    TREASURY_CONTRACT_ADDRESS = to_checksum_address(TREASURY_CONTRACT_ADDRESS)
    for _cid, info in CHAIN_REGISTRY.items():
        if not isinstance(info, dict):
            continue
        for key in ("weth", "multicall3", "arbitrage_contract"):
            if info.get(key):
                info[key] = to_checksum_address(info[key])
        for sec in ("routers", "factories"):
            sec_map = info.get(sec)
            if isinstance(sec_map, dict):
                for k, v in list(sec_map.items()):
                    if v:
                        sec_map[k] = to_checksum_address(v)
        tokens_map = info.get("tokens")
        if isinstance(tokens_map, dict):
            for _sym, tok in tokens_map.items():
                if isinstance(tok, dict) and tok.get("address"):
                    tok["address"] = to_checksum_address(tok["address"])
        v3_map = info.get("v3_protocols")
        if isinstance(v3_map, dict):
            for _proto, pcfg in v3_map.items():
                if isinstance(pcfg, dict):
                    for fk in ("quoter_v2", "swap_router", "factory", "adapter_address"):
                        if pcfg.get(fk):
                            pcfg[fk] = to_checksum_address(pcfg[fk])


def validate_chain_dex_routers(
    chain_id: Optional[int] = None,
    routers: Optional[Dict[str, str]] = None,
    dexes: Optional[List[str]] = None,
) -> Tuple[bool, str, List[str]]:
    """Validate that a chain configuration has at least two unique, valid DEX router addresses.

    Returns:
        (is_valid, reason, valid_dex_names)
    """
    if chain_id is not None and routers is None:
        chain_info = CHAIN_REGISTRY.get(chain_id)
        if not chain_info:
            return False, "Arbitrage unavailable: fewer than two valid DEX routers configured.", []
        routers = chain_info.get("routers", {})
        if dexes is None:
            dexes = chain_info.get("dexes", list(routers.keys()))
    elif routers is None:
        routers = DEX_ROUTERS
        if dexes is None:
            dexes = SUPPORTED_DEXES

    if dexes is None:
        dexes = list(routers.keys())

    # Map normalized lowercase router addresses to assigned DEX names
    address_to_dexes: Dict[str, List[str]] = {}
    valid_dexes: List[str] = []

    for dex in dexes:
        addr = routers.get(dex)
        if not addr or not is_valid_ethereum_address(addr):
            continue
        norm_addr = addr.strip().lower()
        if norm_addr not in address_to_dexes:
            address_to_dexes[norm_addr] = []
        address_to_dexes[norm_addr].append(dex)
        valid_dexes.append(dex)

    # Check for identical router addresses assigned across distinct DEXes
    for norm_addr, assigned_dexes in address_to_dexes.items():
        if len(assigned_dexes) > 1:
            print(
                f"[ROUTER VALIDATION] Identical router address {norm_addr} configured for multiple DEXes: {assigned_dexes}",
                flush=True
            )

    unique_router_count = len(address_to_dexes)
    if unique_router_count < 2:
        return False, "Arbitrage unavailable: fewer than two valid DEX routers configured.", valid_dexes

    return True, "Valid DEX routers configured.", valid_dexes


def get_v2_protocol_config(dex_name: str, chain_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Return optional per-DEX V2 config (factory, router, fee_bps, fee_pct) on chain_id."""
    cid = int(chain_id if chain_id is not None else CHAIN_ID)
    v2_map = CHAIN_REGISTRY.get(cid, {}).get("v2_protocols") or {}
    if dex_name in v2_map:
        return dict(v2_map[dex_name])
    d_low = str(dex_name or "").strip().lower()
    for k, v in v2_map.items():
        if k.lower() == d_low:
            return dict(v)
    return None


def get_v2_fee_pct(dex_name: str, chain_id: Optional[int] = None) -> float:
    """Return per-DEX V2 swap fee percentage (e.g. 0.25 for PancakeSwap_V2, 0.30 default)."""
    cfg = get_v2_protocol_config(dex_name, chain_id=chain_id)
    if cfg:
        if cfg.get("fee_pct") is not None:
            return float(cfg["fee_pct"])
        if cfg.get("fee_bps") is not None:
            return round(float(cfg["fee_bps"]) / 100.0, 4)
    return float(DEX_PROTOCOL_FEE_PCT)


def get_v2_fee_bps(dex_name: str, chain_id: Optional[int] = None) -> int:
    """Return per-DEX V2 swap fee in standard basis points (e.g. 25 for 0.25%, 30 for 0.30%)."""
    cfg = get_v2_protocol_config(dex_name, chain_id=chain_id)
    if cfg and cfg.get("fee_bps") is not None:
        return int(cfg["fee_bps"])
    return int(round(get_v2_fee_pct(dex_name, chain_id=chain_id) * 100))


def get_v3_protocol_config(dex_name: str, chain_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Return V3 QuoterV2/SwapRouter configuration if dex_name is configured as a V3 protocol on chain_id."""
    cid = int(chain_id if chain_id is not None else CHAIN_ID)
    v3_map = CHAIN_REGISTRY.get(cid, {}).get("v3_protocols") or {}
    if dex_name in v3_map:
        return dict(v3_map[dex_name])
    d_low = str(dex_name or "").strip().lower()
    for k, v in v3_map.items():
        if k.lower() == d_low:
            return dict(v)
    return None


def is_v3_dex(dex_name: str, chain_id: Optional[int] = None) -> bool:
    """Return True if dex_name is a Uniswap-V3 / PancakeSwap-V3 style protocol on chain_id."""
    return get_v3_protocol_config(dex_name, chain_id=chain_id) is not None


def resolve_v3_adapter_address(dex_name: str, chain_id: Optional[int] = None) -> str:
    """Resolve configured V3ToV2RouterAdapter address for a V3 DEX on chain_id, or empty string if QUOTE_ONLY."""
    cfg = get_v3_protocol_config(dex_name, chain_id=chain_id)
    if not cfg:
        return ""
    env_key = str(cfg.get("adapter_env") or "").strip()
    if env_key and env_key in os.environ:
        env_val = str(os.environ.get(env_key) or "").strip()
        return to_checksum_address(env_val) if is_valid_ethereum_address(env_val) else ""
    addr = str(cfg.get("adapter_address") or "").strip()
    if addr and is_valid_ethereum_address(addr):
        return to_checksum_address(addr)
    return ""


ROUTER_TYPE_V2 = 0
ROUTER_TYPE_UNISWAP_V3 = 1
ROUTER_TYPE_PANCAKESWAP_V3 = 2
ROUTER_TYPE_CAMELOT_V3 = 3

TRIANGULAR_BRIDGE_PAIRS_42161 = ("ARB/WETH", "GMX/WETH", "PENDLE/WETH", "MAGIC/WETH")


def get_dex_router_type(
    dex_name: str,
    chain_id: Optional[int] = None,
    *,
    ignore_adapter: bool = False,
) -> int:
    """Return DexArbitrage.sol RouterType enum value (0=V2, 1=UNISWAP_V3, 2=PANCAKESWAP_V3, 3=CAMELOT_V3)."""
    if not ignore_adapter and resolve_v3_adapter_address(str(dex_name), chain_id=chain_id):
        return ROUTER_TYPE_V2
    cfg = get_v3_protocol_config(str(dex_name), chain_id=chain_id)
    if not cfg:
        return ROUTER_TYPE_V2
    d_low = str(dex_name or "").strip().lower()
    if str(cfg.get("protocol_type") or "").lower() == "algebra" or "camelot" in d_low:
        return ROUTER_TYPE_CAMELOT_V3
    if "pancake" in d_low:
        return ROUTER_TYPE_PANCAKESWAP_V3
    return ROUTER_TYPE_UNISWAP_V3


def resolve_v3_execution_router(
    dex_name: str,
    chain_id: Optional[int] = None,
    *,
    ignore_adapter: bool = False,
) -> str:
    """Return configured V2 adapter if present (unless ignore_adapter), otherwise native V3 SwapRouter address."""
    adapter = "" if ignore_adapter else resolve_v3_adapter_address(str(dex_name), chain_id=chain_id)
    if adapter:
        return adapter
    cfg = get_v3_protocol_config(str(dex_name), chain_id=chain_id) or {}
    swap_router = str(cfg.get("swap_router") or "").strip()
    if swap_router and is_valid_ethereum_address(swap_router):
        return to_checksum_address(swap_router)
    cid = int(chain_id if chain_id is not None else CHAIN_ID)
    router = str(CHAIN_REGISTRY.get(cid, {}).get("routers", {}).get(dex_name) or "").strip()
    return to_checksum_address(router) if is_valid_ethereum_address(router) else ""


def resolve_chain_arbitrage_contract(
    chain_id: Optional[int] = None,
    user_settings: Optional[Dict[str, Any]] = None,
) -> str:
    """Resolve configured DexArbitrage contract address for chain_id from user settings, chain registry, or env."""
    cid = int(chain_id if chain_id is not None else CHAIN_ID)
    if isinstance(user_settings, dict):
        cmap = user_settings.get("contract_addresses")
        if isinstance(cmap, dict):
            c_addr = str(cmap.get(str(cid)) or cmap.get(cid) or "").strip()
            if is_valid_ethereum_address(c_addr):
                return to_checksum_address(c_addr)
        u_cid = user_settings.get("chain_id")
        if u_cid is None or int(u_cid) == cid:
            u_addr = str(user_settings.get("contract_address") or "").strip()
            if is_valid_ethereum_address(u_addr):
                return to_checksum_address(u_addr)
    reg_addr = str(CHAIN_REGISTRY.get(cid, {}).get("arbitrage_contract") or "").strip()
    if is_valid_ethereum_address(reg_addr):
        return to_checksum_address(reg_addr)
    if cid == 42161:
        env_arb = str(os.getenv("ARBITRUM_ARBITRAGE_CONTRACT", os.getenv("ARB_ARBITRAGE_CONTRACT", "")) or "").strip()
        if is_valid_ethereum_address(env_arb):
            return to_checksum_address(env_arb)
    env_global = str(ARBITRAGE_CONTRACT_ADDRESS or os.getenv("ARBITRAGE_CONTRACT_ADDRESS", "") or "").strip()
    return to_checksum_address(env_global) if is_valid_ethereum_address(env_global) else ""


def is_v3_adapter_configured(dex_name: Any, chain_id: Optional[Any] = None) -> bool:
    """Return True if a V3 protocol has a valid V2-compatible router adapter configured for atomic execution.

    Supports both is_v3_adapter_configured(dex_name, chain_id=42161) and
    is_v3_adapter_configured(42161, dex_name).
    """
    if isinstance(dex_name, int) and isinstance(chain_id, str):
        dex_name, chain_id = chain_id, dex_name
    elif isinstance(dex_name, int) and chain_id is None:
        v3_map = CHAIN_REGISTRY.get(dex_name, {}).get("v3_protocols") or {}
        return bool(v3_map) and all(bool(resolve_v3_adapter_address(d, chain_id=dex_name)) for d in v3_map)
    return bool(resolve_v3_adapter_address(str(dex_name), chain_id=chain_id))


def validate_all_chain_configurations() -> Dict[int, Dict[str, Any]]:
    """Inspect and validate DEX routers across all registered chains on startup.

    Logs configuration status for each chain and ensures no identical routers are silently permitted.
    """
    results = {}
    for cid, info in CHAIN_REGISTRY.items():
        is_valid, reason, valid_dexes = validate_chain_dex_routers(cid)
        results[cid] = {
            "name": info.get("name", ""),
            "label": info.get("label", ""),
            "is_valid": is_valid,
            "reason": reason,
            "valid_dexes": valid_dexes,
            "routers": info.get("routers", {}),
        }
        if not is_valid:
            print(
                f"[STARTUP ROUTER VALIDATION] Chain {cid} ({info.get('name')}): {reason}",
                flush=True
            )
        else:
            print(
                f"[STARTUP ROUTER VALIDATION] Chain {cid} ({info.get('name')}): OK ({len(valid_dexes)} DEXes)",
                flush=True
            )
    return results


def validate_config():
    valid_modes = {"MOCK", "TESTNET", "LIVE"}
    if TRADING_MODE not in valid_modes:
        raise RuntimeError(
            f"Invalid TRADING_MODE: '{TRADING_MODE}'. Must be one of: {valid_modes}"
        )

    if not SUPPORTED_DEXES:
        raise RuntimeError("No decentralized exchanges configured.")

    for dex in SUPPORTED_DEXES:
        if dex not in DEX_ROUTERS:
            raise RuntimeError(f"Router address not configured for DEX: {dex}")

    # Startup normalization & inspection of all registered chain DEX routers
    _normalize_all_configured_checksums()
    validate_all_chain_configurations()

    # Enforce router uniqueness in active chain if LIVE
    if TRADING_MODE == "LIVE":
        is_valid, reason, _ = validate_chain_dex_routers(CHAIN_ID)
        if not is_valid:
            raise RuntimeError(f"Cannot start in LIVE mode on chain {CHAIN_ID}: {reason}")

    if DEFAULT_TRADE_AMOUNT <= 0:
        raise RuntimeError("DEFAULT_TRADE_AMOUNT must be greater than zero.")

    if MIN_TRADE_AMOUNT <= 0:
        raise RuntimeError("MIN_TRADE_AMOUNT must be greater than zero.")

    if MAX_TRADE_AMOUNT < MIN_TRADE_AMOUNT:
        raise RuntimeError("MAX_TRADE_AMOUNT must be >= MIN_TRADE_AMOUNT.")

    if MIN_PROFIT_USDT < 0:
        raise RuntimeError("MIN_PROFIT_USDT cannot be negative.")

    if MIN_PROFIT_PERCENT < 0:
        raise RuntimeError("MIN_PROFIT_PERCENT cannot be negative.")

    if SLIPPAGE_PCT < 0:
        raise RuntimeError("SLIPPAGE_PCT cannot be negative.")

    if MAX_PRICE_IMPACT_PCT <= 0:
        raise RuntimeError("MAX_PRICE_IMPACT_PCT must be positive.")

    if MAX_GAS_PRICE_GWEI <= 0:
        raise RuntimeError("MAX_GAS_PRICE_GWEI must be positive.")


# Run validation on import
validate_config()
