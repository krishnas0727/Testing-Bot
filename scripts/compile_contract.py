#!/usr/bin/env python3
"""Compile contracts/DexArbitrage.sol into build/DexArbitrage.json using solcx.

Produces a deterministic artifact containing contractName, compilerVersion,
optimizerRuns, sourceHash, abi, and 0x-prefixed bytecode for both Python live
execution/deployment scripts and MetaMask browser deployment.
"""

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict

import solcx

BASE_DIR = Path(__file__).resolve().parents[1]
CONTRACT_PATH = BASE_DIR / "contracts" / "DexArbitrage.sol"
ARTIFACT_PATH = BASE_DIR / "build" / "DexArbitrage.json"
V3_ADAPTER_CONTRACT_PATH = BASE_DIR / "contracts" / "V3ToV2RouterAdapter.sol"
V3_ADAPTER_ARTIFACT_PATH = BASE_DIR / "build" / "V3ToV2RouterAdapter.json"


def _compile_solidity_contract(
    contract_path: Path,
    artifact_path: Path,
    contract_name: str,
    optimizer_runs: int = 200,
) -> Dict[str, Any]:
    """Compile a Solidity source file with optimizer enabled and persist its JSON artifact."""
    if not contract_path.is_file():
        raise FileNotFoundError(f"Solidity source not found: {contract_path}")

    source_bytes = contract_path.read_bytes()
    source_text = source_bytes.decode("utf-8")
    source_hash = hashlib.sha256(source_bytes).hexdigest()

    installed = solcx.get_installed_solc_versions()
    if not installed:
        solcx.install_solc("0.8.20")
        installed = solcx.get_installed_solc_versions()
    solc_ver = installed[0]

    compiled = solcx.compile_source(
        source_text,
        output_values=["abi", "bin"],
        solc_version=solc_ver,
        optimize=True,
        optimize_runs=optimizer_runs,
    )

    contract_entry = None
    for key, val in compiled.items():
        if key == contract_name or key.endswith(f":{contract_name}"):
            contract_entry = val
            break
    if not contract_entry:
        raise RuntimeError(f"Compiled output missing {contract_name} contract entry.")

    abi = contract_entry.get("abi") or []
    raw_bin = str(contract_entry.get("bin") or "").strip()
    if not abi or not raw_bin:
        raise RuntimeError(f"Compiled {contract_name} artifact is missing ABI or bytecode.")

    bytecode = raw_bin if raw_bin.startswith("0x") else f"0x{raw_bin}"
    artifact = {
        "contractName": contract_name,
        "compilerVersion": str(solc_ver),
        "optimizerRuns": int(optimizer_runs),
        "sourceHash": source_hash,
        "abi": abi,
        "bytecode": bytecode,
    }

    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    with open(artifact_path, "w", encoding="utf-8") as fh:
        json.dump(artifact, fh, indent=2)
    return artifact


def compile_dex_arbitrage(
    contract_path: Path = CONTRACT_PATH,
    artifact_path: Path = ARTIFACT_PATH,
    optimizer_runs: int = 200,
) -> Dict[str, Any]:
    """Compile DexArbitrage.sol with Solidity optimizer enabled and persist artifact JSON."""
    return _compile_solidity_contract(contract_path, artifact_path, "DexArbitrage", optimizer_runs=optimizer_runs)


def compile_v3_adapter(
    contract_path: Path = V3_ADAPTER_CONTRACT_PATH,
    artifact_path: Path = V3_ADAPTER_ARTIFACT_PATH,
    optimizer_runs: int = 200,
) -> Dict[str, Any]:
    """Compile V3ToV2RouterAdapter.sol with Solidity optimizer enabled and persist artifact JSON."""
    return _compile_solidity_contract(contract_path, artifact_path, "V3ToV2RouterAdapter", optimizer_runs=optimizer_runs)


if __name__ == "__main__":
    try:
        for fn, path in ((compile_dex_arbitrage, ARTIFACT_PATH), (compile_v3_adapter, V3_ADAPTER_ARTIFACT_PATH)):
            art = fn()
            print(
                f"[COMPILE OK] {art['contractName']} | solc={art['compilerVersion']} | "
                f"abi_entries={len(art['abi'])} | bytecode_len={len(art['bytecode'])} | "
                f"sourceHash={art['sourceHash']}"
            )
            print(f"Artifact written to: {path}")
    except Exception as exc:
        print(f"[COMPILE FAILED] {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
