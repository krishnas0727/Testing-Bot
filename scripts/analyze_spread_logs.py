#!/usr/bin/env python3
"""Analyze 5-day ArbiPulse spread log CSV archives (IST) for route quality, hourly volatility, and thresholds."""

import argparse
import csv
import glob
import math
import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def _parse_float(val: Any, default: float = 0.0) -> float:
    try:
        s = str(val or "").strip().replace("%", "").replace("$", "").replace("+", "")
        if not s:
            return default
        v = float(s)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _extract_ist_hour(ts_str: str) -> Optional[int]:
    m = re.search(r"\b(\d{2}):\d{2}:\d{2}\b", str(ts_str or ""))
    if not m:
        return None
    hr = int(m.group(1))
    return hr if 0 <= hr <= 23 else None


def _normalize_row(row: Dict[str, str]) -> Optional[Dict[str, Any]]:
    pair = (row.get("Max-Diff Pair") or row.get("pair") or "").strip()
    if not pair or pair.upper() == "WARMING_UP":
        return None

    route = (row.get("Best V3 Route") or "").strip()
    if not route:
        buy_d = (row.get("buy_dex") or "").strip()
        sell_d = (row.get("sell_dex") or "").strip()
        if buy_d and sell_d:
            route = f"{buy_d} -> {sell_d}"
    if not route or "WARMING_UP" in route.upper():
        return None

    ts_ist = (row.get("Time IST") or row.get("timestamp_ist") or "").strip()
    spread_pct = _parse_float(row.get("Max Spread %") if "Max Spread %" in row else row.get("max_spread_pct"))
    req_spread_pct = _parse_float(row.get("Required Spread %") if "Required Spread %" in row else row.get("required_spread_pct"))
    est_net = _parse_float(row.get("Est. Net") if "Est. Net" in row else row.get("est_net_usdt"))

    return {
        "timestamp_ist": ts_ist,
        "hour_ist": _extract_ist_hour(ts_ist),
        "pair": pair,
        "route": route,
        "buy_price": _parse_float(row.get("Buy Price") if "Buy Price" in row else row.get("buy_price")),
        "sell_price": _parse_float(row.get("Sell Price") if "Sell Price" in row else row.get("sell_price")),
        "spread_pct": spread_pct,
        "req_spread_pct": req_spread_pct,
        "est_net": est_net,
    }


def load_csv_rows(csv_paths: List[Path]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for path in csv_paths:
        with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            reader = csv.DictReader(fh)
            for raw in reader:
                norm = _normalize_row(raw)
                if norm is not None:
                    rows.append(norm)
    return rows


def analyze_rows(rows: List[Dict[str, Any]], base_trade_usd: float = 20.0) -> None:
    if not rows:
        print("No valid spread log rows found.")
        return

    total_rows = len(rows)
    pos_rows = [r for r in rows if r["est_net"] > 0.0]

    print("=" * 72)
    print(f"ArbiPulse Historical Spread Archive Analysis ({total_rows:,} active ticks)")
    print(f"Positive-Net (+net) Opportunities: {len(pos_rows):,} ({(len(pos_rows) / total_rows) * 100.0:.2f}%)")
    if pos_rows:
        peak = max(pos_rows, key=lambda r: r["spread_pct"])
        best_net = max(pos_rows, key=lambda r: r["est_net"])
        print(f"Peak +net Spread: +{peak['spread_pct']:.4f}% on {peak['pair']} ({peak['route']}) @ {peak['timestamp_ist']}")
        print(f"Best Est. Net:    +${best_net['est_net']:.4f} on {best_net['pair']} ({best_net['route']}) @ {best_net['timestamp_ist']}")
    print("=" * 72)

    # 1. Top pairs & routes by +net count
    route_stats: Dict[Tuple[str, str], Dict[str, Any]] = defaultdict(lambda: {"total": 0, "pos": 0, "sum_net": 0.0, "max_net": -999.0, "max_spread": 0.0})
    for r in rows:
        key = (r["pair"], r["route"])
        st = route_stats[key]
        st["total"] += 1
        st["max_spread"] = max(st["max_spread"], r["spread_pct"])
        if r["est_net"] > 0.0:
            st["pos"] += 1
            st["sum_net"] += r["est_net"]
            st["max_net"] = max(st["max_net"], r["est_net"])

    print("\n1) TOP PAIRS & DEX ROUTES BY +NET OPPORTUNITY COUNT")
    print(f"{'Pair':<13} {'Route':<32} {'+Net':>7} {'Total':>8} {'Avg +Net':>10} {'Max +Net':>10} {'Peak %':>9}")
    print("-" * 95)
    ranked_routes = sorted(route_stats.items(), key=lambda kv: (kv[1]["pos"], kv[1]["sum_net"]), reverse=True)
    for (pair, route), st in ranked_routes[:15]:
        avg_net = (st["sum_net"] / st["pos"]) if st["pos"] > 0 else 0.0
        max_net = st["max_net"] if st["pos"] > 0 else 0.0
        print(f"{pair:<13} {route:<32} {st['pos']:>7,} {st['total']:>8,} ${avg_net:>8.4f} ${max_net:>8.4f} {st['max_spread']:>8.4f}%")

    # 2. Best IST hours for volatility
    hour_stats: Dict[int, Dict[str, Any]] = defaultdict(lambda: {"total": 0, "pos": 0, "sum_spread": 0.0, "max_spread": 0.0})
    for r in rows:
        hr = r["hour_ist"]
        if hr is None:
            continue
        hs = hour_stats[hr]
        hs["total"] += 1
        hs["sum_spread"] += r["spread_pct"]
        hs["max_spread"] = max(hs["max_spread"], r["spread_pct"])
        if r["est_net"] > 0.0:
            hs["pos"] += 1

    print("\n2) BEST HOURS OF THE DAY (IST) FOR VOLATILITY")
    print(f"{'IST Hour':<10} {'+Net Hits':>10} {'Ticks':>9} {'Avg Spread %':>14} {'Max Spread %':>14}")
    print("-" * 62)
    ranked_hours = sorted(hour_stats.items(), key=lambda kv: (kv[1]["pos"], kv[1]["max_spread"]), reverse=True)
    for hr, hs in ranked_hours[:10]:
        avg_sp = hs["sum_spread"] / max(1, hs["total"])
        print(f"{hr:02d}:00 IST  {hs['pos']:>10,} {hs['total']:>9,} {avg_sp:>13.4f}% {hs['max_spread']:>13.4f}%")

    # 3. Recommended minimum spread & trade size thresholds
    req_spreads = sorted(r["req_spread_pct"] for r in rows if r["req_spread_pct"] > 0.0)
    pos_spreads = sorted(r["spread_pct"] for r in pos_rows if r["spread_pct"] > 0.0)
    median_req = req_spreads[len(req_spreads) // 2] if req_spreads else 0.15
    p25_pos_spread = pos_spreads[max(0, int(len(pos_spreads) * 0.25))] if pos_spreads else median_req

    print("\n3) RECOMMENDED MINIMUM SPREAD & TRADE SIZE THRESHOLDS")
    print(f"Observed Median Required Spread %: {median_req:.4f}%")
    if pos_spreads:
        print(f"25th-Percentile +Net Spread %:    {p25_pos_spread:.4f}%")
    print(f"Recommended Min Spread Trigger:   {max(median_req, 0.12):.4f}% (V3 0.01%-0.05% pools)")
    print("\nEstimated Break-Even & Scaled Net Impact (assuming ~$0.012 Arbitrum L1+L2 gas + 0.06% 2-leg V3 fee):")
    for sz in (20.0, 50.0, 100.0, 250.0, 500.0):
        gas_pct = (0.012 / sz) * 100.0
        be_pct = 0.06 + gas_pct
        print(f"  - ${sz:>5.0f} USD trade size -> gas overhead {gas_pct:.4f}% | est. break-even ~{be_pct:.4f}%")
    print("  -> Recommendation: Keep MAX_TRADE_SIZE_USD=500.0 and probe ($20, $50, $100, $250, $500) via QuoterV2,")
    print(f"     clamped to live wallet balance, vs fixed ${base_trade_usd:.0f} where fixed gas eats small spreads.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Analyze ArbiPulse 5-day IST spread log CSV files.")
    parser.add_argument("--csv", type=str, default="", help="Path to a single spread log CSV file.")
    parser.add_argument("--dir", type=str, default="logs", help="Directory containing spread_logs_*.csv files (default: logs).")
    parser.add_argument("--base-size", type=float, default=20.0, help="Current baseline trade size in USD (default: 20).")
    args = parser.parse_args()

    if args.csv:
        paths = [Path(args.csv)]
    else:
        paths = sorted(Path(p) for p in glob.glob(os.path.join(args.dir, "spread_logs_*.csv")))

    paths = [p for p in paths if p.exists()]
    if not paths:
        print(f"No CSV files found in {args.csv or args.dir}.")
        return

    print(f"Reading {len(paths)} CSV file(s): {', '.join(p.name for p in paths)}")
    rows = load_csv_rows(paths)
    analyze_rows(rows, base_trade_usd=args.base_size)


if __name__ == "__main__":
    main()
