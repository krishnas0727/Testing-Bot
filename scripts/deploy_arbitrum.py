#!/usr/bin/env python3
"""One-command deployment script for V3-enabled DexArbitrage.sol on Arbitrum One (chain_id=42161).

Usage:
    python scripts/deploy_arbitrum.py              # Deploy using PRIVATE_KEY from .env
    python scripts/deploy_arbitrum.py --dry-run    # Validate artifact, RPC, balance & gas without broadcasting
    python scripts/deploy_arbitrum.py --save-env   # Persist deployed address to .env after confirmation
"""

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))

from dotenv import load_dotenv
from web3 import Web3
from eth_account import Account

import config
from dex_contract import load_dex_arbitrage_artifact
from scripts.compile_contract import compile_dex_arbitrage

ARBITRUM_CHAIN_ID = 42161


def _persist_deployed_address_env(contract_address: str, env_path: Path) -> None:
    """Write ARBITRUM_ARBITRAGE_CONTRACT and ARBITRAGE_CONTRACT_ADDRESS into .env."""
    existing = env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
    targets = {
        "ARBITRUM_ARBITRAGE_CONTRACT": contract_address,
        "ARBITRAGE_CONTRACT_ADDRESS": contract_address,
    }
    seen = set()
    updated = []
    for line in existing:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            k = line.split("=", 1)[0].strip()
            if k in targets:
                updated.append(f"{k}={targets[k]}")
                seen.add(k)
                continue
        updated.append(line)
    for k, v in targets.items():
        if k not in seen:
            updated.append(f"{k}={v}")
    env_path.write_text("\n".join(updated) + "\n", encoding="utf-8")


def deploy_arbitrum_dex_arbitrage(
    *,
    rpc_url: Optional[str] = None,
    private_key: Optional[str] = None,
    compile_first: bool = True,
    dry_run: bool = False,
    save_env: bool = False,
) -> Dict[str, Any]:
    """Compile (optional) and deploy V3-capable DexArbitrage.sol onto Arbitrum One (42161)."""
    load_dotenv(BASE_DIR / ".env")
    arb_info = config.CHAIN_REGISTRY.get(ARBITRUM_CHAIN_ID, {})
    eff_rpc = (
        str(rpc_url or "").strip()
        or os.getenv("ARBITRUM_RPC_URL", "").strip()
        or os.getenv("RPC_URL", "").strip()
        or str(arb_info.get("rpc_url") or "https://arb1.arbitrum.io/rpc")
    )
    eff_pk = str(private_key or os.getenv("DEPLOYER_PRIVATE_KEY") or os.getenv("PRIVATE_KEY") or config.PRIVATE_KEY or "").strip()

    if compile_first:
        try:
            artifact = compile_dex_arbitrage()
        except Exception:
            artifact = load_dex_arbitrage_artifact()
    else:
        artifact = load_dex_arbitrage_artifact()

    w3 = Web3(Web3.HTTPProvider(eff_rpc, request_kwargs={"timeout": 15}))
    if not w3.is_connected():
        raise RuntimeError(f"Unable to connect to Arbitrum One RPC: {eff_rpc}")
    actual_cid = int(w3.eth.chain_id)
    if actual_cid != ARBITRUM_CHAIN_ID:
        raise RuntimeError(f"Connected RPC is chain {actual_cid}, expected Arbitrum One ({ARBITRUM_CHAIN_ID}).")

    if not eff_pk:
        raise RuntimeError("PRIVATE_KEY (or DEPLOYER_PRIVATE_KEY) is required to deploy DexArbitrage.sol.")

    acct = Account.from_key(eff_pk)
    eth_bal = w3.eth.get_balance(acct.address)
    factory = w3.eth.contract(abi=artifact["abi"], bytecode=artifact["bytecode"])
    gas_est = int(factory.constructor().estimate_gas({"from": acct.address}))
    gas_price = int(w3.eth.gas_price)
    est_cost_wei = int(gas_est * gas_price * 1.25)

    if dry_run:
        return {
            "success": True,
            "dry_run": True,
            "chain_id": actual_cid,
            "deployer": acct.address,
            "balance_eth": eth_bal / 1e18,
            "gas_estimate": gas_est,
            "estimated_cost_eth": est_cost_wei / 1e18,
            "source_hash": artifact.get("sourceHash", ""),
        }

    if eth_bal < est_cost_wei:
        raise RuntimeError(
            f"Insufficient ETH for deployment gas: balance={eth_bal / 1e18:.6f} ETH < needed={est_cost_wei / 1e18:.6f} ETH."
        )

    tx = factory.constructor().build_transaction({
        "from": acct.address,
        "nonce": w3.eth.get_transaction_count(acct.address, "pending"),
        "chainId": ARBITRUM_CHAIN_ID,
        "gas": int(gas_est * 1.25),
        "maxFeePerGas": int(gas_price * 2),
        "maxPriorityFeePerGas": max(1_000_000, int(gas_price * 0.1)),
        "type": 2,
    })
    signed = acct.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60, poll_latency=0.5)
    if int(receipt.get("status", 0)) != 1:
        raise RuntimeError(f"Deployment transaction reverted: {tx_hash.hex()}")

    deployed_addr = Web3.to_checksum_address(receipt["contractAddress"])
    deployed = w3.eth.contract(address=deployed_addr, abi=artifact["abi"])
    v3_ok = bool(deployed.functions.supportsV3().call())

    if save_env:
        _persist_deployed_address_env(deployed_addr, BASE_DIR / ".env")

    return {
        "success": True,
        "dry_run": False,
        "chain_id": ARBITRUM_CHAIN_ID,
        "contract_address": deployed_addr,
        "tx_hash": tx_hash.hex(),
        "deployer": acct.address,
        "supports_v3": v3_ok,
        "source_hash": artifact.get("sourceHash", ""),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Deploy V3-enabled DexArbitrage.sol on Arbitrum One (42161).")
    parser.add_argument("--rpc-url", default=None, help="Arbitrum One RPC URL override")
    parser.add_argument("--no-compile", action="store_true", help="Skip solcx compile and use build/DexArbitrage.json")
    parser.add_argument("--dry-run", action="store_true", help="Estimate deployment gas without broadcasting")
    parser.add_argument("--save-env", action="store_true", help="Save deployed address to .env")
    args = parser.parse_args()

    try:
        res = deploy_arbitrum_dex_arbitrage(
            rpc_url=args.rpc_url,
            compile_first=not args.no_compile,
            dry_run=args.dry_run,
            save_env=args.save_env,
        )
        print(res)
        return 0
    except Exception as exc:
        print(f"[DEPLOY FAILED] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
