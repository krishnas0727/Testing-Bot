#!/usr/bin/env python3
"""Safe Testnet Deployment Script for contracts/DexArbitrage.sol.

Default target: Sepolia Testnet (chain ID 11155111).
Refuses any non-testnet chain unless --allow-mainnet is explicitly supplied.
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

BASE_DIR = Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config
from dex_contract import load_dex_arbitrage_artifact


def validate_deploy_target(chain_id: int, allow_mainnet: bool = False) -> Dict[str, Any]:
    """Verify chain_id is registered and enforce testnet-only deployment safety guard."""
    if chain_id not in config.CHAIN_REGISTRY:
        raise ValueError(f"Unsupported chain ID: {chain_id}")
    chain_info = config.CHAIN_REGISTRY[chain_id]
    if not config.is_chain_testnet(chain_id) and not allow_mainnet:
        raise PermissionError(
            f"Refusing deployment to mainnet chain {chain_id} ({chain_info.get('label', chain_info.get('name'))}) "
            "without explicit --allow-mainnet flag."
        )
    return chain_info


def deploy_dex_arbitrage(
    chain_id: int = 11155111,
    allow_mainnet: bool = False,
    private_key: Optional[str] = None,
    rpc_url: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Compile-verify, estimate gas, deploy DexArbitrage.sol, verify owner, and record deployment JSON."""
    chain_info = validate_deploy_target(chain_id, allow_mainnet=allow_mainnet)

    raw_key = (
        private_key
        or os.getenv("DEPLOYER_PRIVATE_KEY", "")
        or os.getenv("PRIVATE_KEY", "")
        or getattr(config, "PRIVATE_KEY", "")
    ).strip()
    if not raw_key:
        raise ValueError("Missing DEPLOYER_PRIVATE_KEY or PRIVATE_KEY for contract deployment.")

    from web3 import Web3
    from eth_account import Account

    try:
        acct = Account.from_key(raw_key)
    except Exception as exc:
        raise ValueError(f"Invalid deployer private key format: {type(exc).__name__}") from None

    target_rpc = (rpc_url or chain_info.get("rpc_url") or config.RPC_URL).strip()
    w3 = Web3(Web3.HTTPProvider(target_rpc, request_kwargs={"timeout": 25}))
    if not w3.is_connected():
        raise ConnectionError(f"Unable to connect to RPC endpoint for chain {chain_id}: {target_rpc}")

    rpc_chain_id = int(w3.eth.chain_id)
    if rpc_chain_id != chain_id:
        raise ValueError(f"RPC chain ID mismatch: connected RPC reports {rpc_chain_id}, expected {chain_id}.")

    artifact = load_dex_arbitrage_artifact()
    abi = artifact["abi"]
    bytecode = artifact["bytecode"]

    contract_factory = w3.eth.contract(abi=abi, bytecode=bytecode)
    gas_estimate = int(contract_factory.constructor().estimate_gas({"from": acct.address}))
    gas_limit = int(gas_estimate * 1.25)

    latest_block = w3.eth.get_block("latest")
    base_fee = int(latest_block.get("baseFeePerGas", 0) or 0)
    try:
        priority_fee = max(1, int(w3.eth.max_priority_fee))
    except Exception:
        priority_fee = int(w3.eth.gas_price)

    bal_wei = int(w3.eth.get_balance(acct.address))
    if base_fee > 0:
        max_fee = base_fee * 2 + priority_fee
        tx_params: Dict[str, Any] = {
            "from": acct.address,
            "nonce": w3.eth.get_transaction_count(acct.address, "pending"),
            "chainId": chain_id,
            "gas": gas_limit,
            "maxFeePerGas": max_fee,
            "maxPriorityFeePerGas": priority_fee,
            "type": 2,
        }
        required_wei = gas_limit * max_fee
    else:
        gas_price = int(w3.eth.gas_price)
        tx_params = {
            "from": acct.address,
            "nonce": w3.eth.get_transaction_count(acct.address, "pending"),
            "chainId": chain_id,
            "gas": gas_limit,
            "gasPrice": gas_price,
        }
        required_wei = gas_limit * gas_price

    if bal_wei < required_wei:
        raise RuntimeError(
            f"Insufficient native balance on {chain_info.get('name')} for deployment: "
            f"have {bal_wei / 1e18:.6f}, need ~{required_wei / 1e18:.6f}."
        )

    if dry_run:
        return {
            "success": True,
            "dry_run": True,
            "chain_id": chain_id,
            "network": chain_info.get("name"),
            "deployer": acct.address,
            "gas_estimate": gas_estimate,
            "gas_limit": gas_limit,
            "required_eth": required_wei / 1e18,
            "balance_eth": bal_wei / 1e18,
            "source_hash": artifact.get("sourceHash", ""),
        }

    tx = contract_factory.constructor().build_transaction(tx_params)
    signed = acct.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=180)
    if int(receipt.get("status", 0)) != 1 or not receipt.get("contractAddress"):
        raise RuntimeError(f"Deployment transaction failed (tx={tx_hash.hex()}, status={receipt.get('status')}).")

    deployed_addr = Web3.to_checksum_address(receipt["contractAddress"])
    deployed_contract = w3.eth.contract(address=deployed_addr, abi=abi)
    onchain_owner = Web3.to_checksum_address(deployed_contract.functions.owner().call())
    if onchain_owner.lower() != acct.address.lower():
        raise RuntimeError(f"Owner verification failed: expected {acct.address}, got {onchain_owner}.")

    tx_hash_hex = tx_hash.hex() if tx_hash.hex().startswith("0x") else f"0x{tx_hash.hex()}"
    record = {
        "network": chain_info.get("name"),
        "chainId": chain_id,
        "contractName": artifact.get("contractName", "DexArbitrage"),
        "contractAddress": deployed_addr,
        "deployer": acct.address,
        "owner": onchain_owner,
        "deploymentTxHash": tx_hash_hex,
        "blockNumber": int(receipt["blockNumber"]),
        "gasUsed": int(receipt["gasUsed"]),
        "sourceHash": artifact.get("sourceHash", ""),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    deploy_file = BASE_DIR / "deployments" / f"deployment-{chain_id}.json"
    deploy_file.parent.mkdir(parents=True, exist_ok=True)
    with open(deploy_file, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=2)

    return {"success": True, "dry_run": False, "deployment_file": str(deploy_file), **record}


def main() -> int:
    parser = argparse.ArgumentParser(description="Deploy DexArbitrage.sol safely to an EVM testnet.")
    parser.add_argument("--chain-id", type=int, default=11155111, help="Target chain ID (default: 11155111 Sepolia)")
    parser.add_argument("--allow-mainnet", action="store_true", help="Explicitly permit mainnet deployment")
    parser.add_argument("--rpc-url", type=str, default=None, help="Optional custom RPC endpoint URL")
    parser.add_argument("--dry-run", action="store_true", help="Run pre-flight gas/balance check without broadcasting")
    args = parser.parse_args()

    try:
        res = deploy_dex_arbitrage(
            chain_id=args.chain_id,
            allow_mainnet=args.allow_mainnet,
            rpc_url=args.rpc_url,
            dry_run=args.dry_run,
        )
        print(json.dumps(res, indent=2))
        return 0
    except Exception as exc:
        print(f"[DEPLOY FAILED] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
