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


def compile_dex_arbitrage(
    contract_path: Path = CONTRACT_PATH,
    artifact_path: Path = ARTIFACT_PATH,
    optimizer_runs: int = 200,
) -> Dict[str, Any]:
    """Compile DexArbitrage.sol with Solidity optimizer enabled and persist artifact JSON."""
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
        if key == "DexArbitrage" or key.endswith(":DexArbitrage"):
            contract_entry = val
            break
    if not contract_entry:
        raise RuntimeError("Compiled output missing DexArbitrage contract entry.")

    abi = contract_entry.get("abi") or []
    raw_bin = str(contract_entry.get("bin") or "").strip()
    if not abi or not raw_bin:
        raise RuntimeError("Compiled DexArbitrage artifact is missing ABI or bytecode.")

    bytecode = raw_bin if raw_bin.startswith("0x") else f"0x{raw_bin}"
    artifact = {
        "contractName": "DexArbitrage",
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


if __name__ == "__main__":
    try:
        art = compile_dex_arbitrage()
        print(
            f"[COMPILE OK] {art['contractName']} | solc={art['compilerVersion']} | "
            f"abi_entries={len(art['abi'])} | bytecode_len={len(art['bytecode'])} | "
            f"sourceHash={art['sourceHash']}"
        )
        print(f"Artifact written to: {ARTIFACT_PATH}")
    except Exception as exc:
        print(f"[COMPILE FAILED] {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
