#!/usr/bin/env python3
"""Analyze 5-day ArbiPulse spread log CSV archives (IST) for route quality, hourly volatility, and thresholds."""

import argparse
import csv
import glob
import math
import os
import re
import sys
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
    clean = {str(k).strip(): v for k, v in (row or {}).items() if k is not None}
    pair = (clean.get("Max-Diff Pair") or clean.get("pair") or "").strip()
    if not pair or pair.upper() == "WARMING_UP":
        return None

    route = (clean.get("Best V3 Route") or "").strip()
    buy_d = (clean.get("buy_dex") or "").strip()
    sell_d = (clean.get("sell_dex") or "").strip()
    if "WARMING_UP" in buy_d.upper() or "WARMING_UP" in sell_d.upper() or "WARMING_UP" in route.upper():
        return None
    if not route:
        if buy_d and sell_d:
            route = f"{buy_d} -> {sell_d}"
        else:
            route = "N/A"

    ts_ist = (clean.get("Time IST") or clean.get("timestamp_ist") or "").strip()
    spread_pct = _parse_float(clean.get("Max Spread %") if "Max Spread %" in clean else clean.get("max_spread_pct"))
    req_spread_pct = _parse_float(clean.get("Required Spread %") if "Required Spread %" in clean else clean.get("required_spread_pct"))
    est_net = _parse_float(clean.get("Est. Net") if "Est. Net" in clean else clean.get("est_net_usdt"))

    return {
        "timestamp_ist": ts_ist,
        "hour_ist": _extract_ist_hour(ts_ist),
        "pair": pair,
        "route": route,
        "buy_price": _parse_float(clean.get("Buy Price") if "Buy Price" in clean else clean.get("buy_price")),
        "sell_price": _parse_float(clean.get("Sell Price") if "Sell Price" in clean else clean.get("sell_price")),
        "spread_pct": spread_pct,
        "req_spread_pct": req_spread_pct,
        "est_net": est_net,
    }


def load_csv_rows(csv_paths: List[Path]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for path in csv_paths:
        with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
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

    # 4. All 9 Arbitrum pair coverage breakdown (why 0-row pairs were hidden)
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        import config as _cfg
        all_arb_pairs = list((_cfg.CHAIN_REGISTRY.get(42161) or {}).get("pairs") or [])
    except Exception:
        all_arb_pairs = [
            "WETH/USDC", "WETH/USDT", "USDC/USDT", "ARB/USDC",
            "GMX/USDC", "PENDLE/USDC", "GMX/WETH", "PENDLE/WETH", "MAGIC/WETH",
        ]

    pair_counts = defaultdict(lambda: {"total": 0, "pos": 0, "max_spread": 0.0, "best_net": -999.0})
    for r in rows:
        ps = pair_counts[r["pair"]]
        ps["total"] += 1
        ps["max_spread"] = max(ps["max_spread"], r["spread_pct"])
        ps["best_net"] = max(ps["best_net"], r["est_net"])
        if r["est_net"] > 0.0:
            ps["pos"] += 1

    print("\n4) ALL 9 ARBITRUM PAIRS COVERAGE IN CSV ARCHIVE")
    print(f"{'Pair':<13} {'CSV Rows':>9} {'+Net':>7} {'Max Spread %':>13} {'Best Net $':>12}  Note")
    print("-" * 82)
    for p in all_arb_pairs:
        ps = pair_counts[p]
        best_n = f"${ps['best_net']:.4f}" if ps["total"] > 0 else "--"
        note = "OK" if ps["total"] > 0 else "0 rows (masked by higher-net pair or not in 6-pair logger)"
        print(f"{p:<13} {ps['total']:>9,} {ps['pos']:>7,} {ps['max_spread']:>12.4f}% {best_n:>12}  {note}")


def print_all_pairs_live_diagnostics(chain_id: int = 42161, trade_amount: float = 20.0) -> None:
    """Query live MC3/QuoterV2 spread + fee tiers across ALL 9 Arbitrum pairs without starting Flask threads."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import arbitrage as _arb
    import config as _cfg
    import dex_engine as _de

    all_pairs = list((_cfg.CHAIN_REGISTRY.get(chain_id) or {}).get("pairs") or [])
    v3_only = _cfg.get_low_fee_v3_only()
    default_fee_pct = float(getattr(_cfg, "DEX_PROTOCOL_FEE_PCT", 0.30))
    live_min_profit = float(
        _cfg.compute_required_net_profit_usdt(
            float(trade_amount),
            min_profit_pct=_cfg.get_min_net_profit_pct(),
            trading_mode="LIVE",
        )
    )
    mc3_by_pair = _de.fetch_all_quotes_multicall3(
        float(trade_amount),
        chain_id=chain_id,
        trading_mode="LIVE",
        pairs=all_pairs,
        include_v2=not v3_only,
    ) or {}

    rows = []
    for pair_str in all_pairs:
        try:
            mkt = _arb.analyze_market(
                custom_amount=float(trade_amount),
                chain_id=chain_id,
                symbol=pair_str,
                trading_mode="LIVE",
                scan_all_pairs=False,
                pre_fetched_quotes=mc3_by_pair.get(pair_str),
                skip_alt_pair_enrich=True,
            ) or {}
        except Exception:
            mkt = {}
        br = mkt.get("best_route") if isinstance(mkt.get("best_route"), dict) else {}
        bd = str(br.get("buy_dex") or mkt.get("buy_dex") or "").strip()
        sd = str(br.get("sell_dex") or mkt.get("sell_dex") or "").strip()
        no_v3_route = bool(br.get("no_v3_route", False) or not (bd and sd))
        route = "NO V3 ROUTE" if no_v3_route else f"{bd} -> {sd}"
        b_bps = int(br.get("buy_fee_tier_bps") or 0)
        s_bps = int(br.get("sell_fee_tier_bps") or 0)
        b_lbl = "DYNAMIC" if "Camelot" in bd else (f"{b_bps / 10000.0:.2f}%" if b_bps > 0 else "--")
        s_lbl = "DYNAMIC" if "Camelot" in sd else (f"{s_bps / 10000.0:.2f}%" if s_bps > 0 else "--")
        fee_lbl = f"{b_lbl} -> {s_lbl}" if not no_v3_route else "--"
        sp = float(br.get("spread_pct") if br.get("spread_pct") is not None else (mkt.get("spread_pct") or 0.0))
        gas_cost_usdt = float(br.get("gas_cost_usdt") if br.get("gas_cost_usdt") is not None else (mkt.get("gas_cost_usdt") or 0.0105))
        if no_v3_route:
            dex_fees_usdt = 0.0
        elif br.get("dex_fees_usdt") is not None:
            dex_fees_usdt = float(br.get("dex_fees_usdt"))
        else:
            b_fee = br.get("buy_fee_pct")
            s_fee = br.get("sell_fee_pct")
            if b_fee is not None or s_fee is not None:
                b_f = float(b_fee if b_fee is not None else default_fee_pct)
                s_f = float(s_fee if s_fee is not None else default_fee_pct)
                dex_fees_usdt = float(trade_amount) * ((b_f + s_f) / 100.0)
            else:
                is_v3_pair = _cfg.is_v3_dex(bd, chain_id=chain_id) and _cfg.is_v3_dex(sd, chain_id=chain_id)
                dex_fees_usdt = float(trade_amount) * (0.0002 if is_v3_pair else 0.006)
        req_sp = float(
            br.get("break_even_pct")
            or br.get("required_spread_pct")
            or round(((dex_fees_usdt + gas_cost_usdt + live_min_profit) / max(float(trade_amount), 1e-6)) * 100.0, 4)
        )
        slip_u = float(br.get("slippage_cost_usdt") or br.get("slippage_usdt") or 0.0)
        gross_u = float(br.get("gross_profit_usdt") if br.get("gross_profit_usdt") is not None else 0.0)
        qv_verified = bool(br.get("onchain_quoter_verified", False))
        net_u = float(br.get("net_profit_usdt") if br.get("net_profit_usdt") is not None else -999.0)
        st = str(br.get("execution_status") or ("NO_V3_ROUTE" if no_v3_route else "EXECUTABLE"))
        rows.append({
            "pair": pair_str,
            "route": route,
            "fee_tier_label": fee_lbl,
            "spread_pct": sp,
            "break_even_pct": req_sp,
            "net_profit_usdt": net_u,
            "dex_fees_usdt": dex_fees_usdt,
            "gas_cost_usdt": gas_cost_usdt,
            "slippage_usdt": slip_u,
            "gross_profit_usdt": gross_u,
            "min_profit_usdt": live_min_profit,
            "qv_verified": qv_verified,
            "status": st,
        })

    rows.sort(key=lambda x: x["net_profit_usdt"], reverse=True)
    print("\n" + "=" * 96)
    print(f"LIVE 9-PAIR ARBITRUM DIAGNOSTICS (chain={chain_id}, size=${trade_amount:.2f})")
    print(f"{'Pair':<13} {'Best V3 Route':<30} {'Fee Tiers':<18} {'Spread %':>9} {'Req %':>8} {'Est Net':>10} {'Status'}")
    print("-" * 96)
    for r in rows:
        net_str = f"${r['net_profit_usdt']:>9.4f}" if r["net_profit_usdt"] > -900 else "      N/A"
        print(
            f"{r['pair']:<13} "
            f"{r['route']:<30} "
            f"{r['fee_tier_label']:<18} "
            f"{r['spread_pct']:>8.4f}% "
            f"{r['break_even_pct']:>7.4f}% "
            f"{net_str} "
            f"{r['status']}"
        )
    if rows:
        w = rows[0]
        print(f"Winner (logged by 1-row/sec CSV): {w['pair']} ({w['route']}) Net=${w['net_profit_usdt']:.4f}")

    focus_pairs = ("WETH/USDC", "USDC/USDT", "WETH/USDT", "ARB/USDC")
    by_pair = {r["pair"]: r for r in rows}
    print(f"\nPER-PAIR COST BREAKDOWN (size=${trade_amount:.2f}, read-only diagnostic):")
    for fp in focus_pairs:
        r = by_pair.get(fp)
        if not r:
            continue
        amt = max(float(trade_amount), 1e-6)
        net_pct = (r["net_profit_usdt"] / amt) * 100.0 if r["net_profit_usdt"] > -900 else 0.0
        gap_pct = r["spread_pct"] - r["break_even_pct"]
        print(
            f"  {fp:<10} | fees=${r['dex_fees_usdt']:.4f} ({(r['dex_fees_usdt']/amt)*100:.4f}%) "
            f"| gas=${r['gas_cost_usdt']:.4f} ({(r['gas_cost_usdt']/amt)*100:.4f}%) "
            f"| slip=${r['slippage_usdt']:.4f} "
            f"| min_profit=${r['min_profit_usdt']:.4f} ({(r['min_profit_usdt']/amt)*100:.4f}%) "
            f"| Req%={r['break_even_pct']:.4f}% "
            f"| Spread-Req={gap_pct:+.4f}% vs EstNet/Size={net_pct:+.4f}% "
            f"(quoter_v2={r['qv_verified']})"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Analyze ArbiPulse 5-day IST spread log CSV files.")
    parser.add_argument("--csv", type=str, default="", help="Path to a single spread log CSV file.")
    parser.add_argument("--dir", type=str, default="logs", help="Directory containing spread_logs_*.csv files (default: logs).")
    parser.add_argument("--base-size", type=float, default=20.0, help="Current baseline trade size in USD (default: 20).")
    parser.add_argument("--live", action="store_true", help="Print live spread & fee-tier diagnostics for ALL 9 Arbitrum pairs.")
    args = parser.parse_args()

    if args.live:
        print_all_pairs_live_diagnostics(chain_id=42161, trade_amount=args.base_size)
        if not args.csv and not glob.glob(os.path.join(args.dir, "spread_logs_*.csv")):
            return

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
