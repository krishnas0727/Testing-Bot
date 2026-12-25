"""100% Decentralized Multi-DEX Arbitrage Engine.

Scans liquidity pools across decentralized exchanges (Uniswap V2, SushiSwap V2),
models constant-product price impact, applies slippage protection,
calculates dynamic on-chain gas costs in USD, and executes atomic smart contract trades.
"""
import time
import math
import threading
from typing import Dict, Any, List, Optional, Tuple

_MARKET_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_MARKET_CACHE_TTL = 2.5
_IN_MEMORY_PAIR_QUOTES: Dict[Tuple[int, str], Dict[str, Dict[str, Any]]] = {}
_EVENT_QUOTE_LOCK = threading.Lock()
_EVENT_EXEC_LOCK = threading.Lock()
_LAST_EVENT_EXEC_TS: Dict[Tuple[int, str], float] = {}

import config
from database import (
    create_database,
    get_today_live_profit,
    load_all_bot_settings,
    resolve_user_contract_address,
    save_trade,
    utc_now_iso,
    utc_now_ms,
)
from dex_engine import (
    fetch_all_quotes_multicall3,
    fetch_v3_quote,
    get_all_dex_quotes,
    get_dex_reserves,
    estimate_arbitrage_gas_cost_usd,
    calculate_amount_out,
    calculate_price_impact,
    calculate_slippage_min_out,
    estimate_optimal_trade_amount,
    execute_atomic_trade,
    is_v3_execution_ready,
    simulate_atomic_arbitrage,
)
from notifier import send_trade_email_async

last_trade_time = 0
last_trade_key = None
_user_last_trade: Dict[int, Tuple[float, Optional[str]]] = {}

_BLUECHIP_TOKENS = frozenset({"WETH", "ETH", "WBTC", "USDC", "USDC.E", "USDT", "DAI", "USDBC"})
_SPREAD_CAPPED_TOKENS = _BLUECHIP_TOKENS | frozenset({"ARB", "GMX", "PENDLE"})


def is_bluechip_pair(symbol: str) -> bool:
    """Return True if every token in a pair/triangular symbol is a blue-chip major asset."""
    parts = [p.strip().upper() for p in str(symbol or "").split("/") if p.strip()]
    return len(parts) >= 2 and all(tok in _BLUECHIP_TOKENS for tok in parts)


def is_spread_capped_pair(symbol: str) -> bool:
    """Return True if a pair/triangular symbol is subject to MAX_REALISTIC_SPREAD_PCT sanity guarding in LIVE mode."""
    parts = [p.strip().upper() for p in str(symbol or "").split("/") if p.strip()]
    return len(parts) >= 2 and all(tok in _SPREAD_CAPPED_TOKENS for tok in parts)


def get_max_realistic_spread_pct(mode: Optional[str] = None) -> float:
    """Return configured maximum realistic DEX spread % (LIVE uses MAX_REALISTIC_SPREAD_PCT; MOCK uses MOCK_MAX_REALISTIC_SPREAD_PCT)."""
    live_cap = float(getattr(config, "MAX_REALISTIC_SPREAD_PCT", 5.0))
    if str(mode or "").strip().upper() == "MOCK":
        return max(live_cap, float(getattr(config, "MOCK_MAX_REALISTIC_SPREAD_PCT", 10.0)))
    return live_cap


def _effective_gas_cost_usd(raw_gas_usd: float, trade_amount: float, chain_id: Optional[int] = None, includes_l1: bool = False, trading_mode: Optional[str] = None) -> float:
    """MOCK keeps a low-cost model for simulation. LIVE/TESTNET uses live L2 gas cost + accurate rollup L1 blob fee."""
    cid = int(chain_id if chain_id is not None else getattr(config, "CHAIN_ID", 42161))
    global_mode = str(getattr(config, "TRADING_MODE", "MOCK")).upper()
    eff_mode = str(trading_mode or global_mode).upper()
    if eff_mode == "MOCK":
        return min(raw_gas_usd, max(0.0001, trade_amount * 0.0005))
    if includes_l1:
        l1 = 0.0
    elif cid == 42161:
        l1 = float(getattr(config, "ARBITRUM_L1_FEE_USD", 0.001))
    elif cid in (8453, 84532):
        l1 = float(getattr(config, "LIVE_L1_FEE_USD", 0.015))
    else:
        l1 = 0.0
    return raw_gas_usd + l1


def opp_net_profit_rank_key(opp: Dict[str, Any]) -> Tuple[int, int, int, float, int, float]:
    """Rank pairs and DEX routes strictly by liquidity/safety guards and simulated Net Profit in USD."""
    not_illiquid = 0 if opp.get("is_illiquid") else 1
    not_unrealistic = 0 if opp.get("unrealistic_spread_guard") else 1
    is_prof = 1 if opp.get("is_profitable") else 0
    net_usd = float(opp.get("net_profit_usdt", -999999.0))
    is_low_fee_v3 = 1 if (
        opp.get("is_v3_route")
        and max(int(opp.get("buy_fee_tier_bps") or 3000), int(opp.get("sell_fee_tier_bps") or 3000)) <= 500
    ) else 0
    return (not_illiquid, not_unrealistic, is_prof, net_usd, is_low_fee_v3, float(opp.get("min_output_usdt", 0.0)))


def select_best_opportunity(opps: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Select the highest net-profit executable, liquid opportunity (never illiquid/QUOTE_ONLY when avoidable)."""
    return next(
        (
            opp for opp in opps
            if opp.get("is_profitable")
            and not opp.get("is_illiquid")
            and opp.get("execution_status", "EXECUTABLE") == "EXECUTABLE"
            and not opp.get("unrealistic_spread_guard")
        ),
        next(
            (
                opp for opp in opps
                if not opp.get("is_illiquid")
                and opp.get("execution_status", "EXECUTABLE") == "EXECUTABLE"
                and not opp.get("unrealistic_spread_guard")
                and float(opp.get("spread_pct", 0.0)) >= -5.0
            ),
            next(
                (
                    opp for opp in opps
                    if not opp.get("is_illiquid")
                    and opp.get("execution_status", "EXECUTABLE") == "EXECUTABLE"
                ),
                next(
                    (opp for opp in opps if opp.get("unrealistic_spread_guard") and not opp.get("is_illiquid")),
                    next(
                        (opp for opp in opps if opp.get("execution_status", "EXECUTABLE") == "EXECUTABLE"),
                        opps[0],
                    ),
                ),
            ),
        ),
    )


def resolve_quote_pool_liquidity_usd(q: Optional[Dict[str, Any]], quote_usd_price: float = 1.0) -> Optional[float]:
    """Resolve pool TVL in USD from a DEX quote dict, returning None when no reserve metrics exist."""
    if not isinstance(q, dict) or not q:
        return None
    q_usd = float(quote_usd_price) if (quote_usd_price and quote_usd_price > 0) else 1.0
    spot = float(q.get("spot_price") or 0.0)
    raw_tvl = q.get("pool_tvl_usd")
    if raw_tvl is not None:
        try:
            tvl_v = float(raw_tvl)
            if math.isfinite(tvl_v) and (tvl_v > 0.0 or q.get("pool_address")):
                return round(tvl_v, 2)
        except (TypeError, ValueError):
            pass
    if q.get("liquidity_usd") is not None:
        try:
            liq_v = float(q["liquidity_usd"])
            if math.isfinite(liq_v) and liq_v >= 0.0:
                return round(liq_v, 2)
        except (TypeError, ValueError):
            pass
    p_base = q.get("pool_base_reserve")
    p_quote = q.get("pool_quote_reserve")
    if (p_base is not None and float(p_base or 0.0) > 0.0) or (p_quote is not None and float(p_quote or 0.0) > 0.0):
        rb = float(p_base or 0.0)
        rq = float(p_quote or 0.0)
        return round((rq + (rb * spot if spot > 0 else rq)) * q_usd, 2)
    if q.get("is_v3") and q.get("pool_address"):
        return 0.0
    if q.get("quote_reserve") is not None or q.get("base_reserve") is not None:
        rq = float(q.get("quote_reserve") or 0.0)
        rb = float(q.get("base_reserve") or 0.0)
        if rq > 0 or rb > 0:
            return round((rq + (rb * spot if spot > 0 else rq)) * q_usd, 2)
        return 0.0
    return None


def should_skip_high_fee_v2_route(buy_dex: str, sell_dex: str, spread_pct: float) -> bool:
    """Skip high-fee (0.30% per leg) V2 pools (ZyberSwap/DeltaSwap/Arbswap/Swapr) unless spread exceeds 1.20%."""
    high_fee_v2 = getattr(config, "HIGH_FEE_V2_DEXES", frozenset({"ZyberSwap_V2", "DeltaSwap_V2", "Arbswap_V2", "Swapr_V2"}))
    min_spread = float(getattr(config, "HIGH_FEE_V2_MIN_SPREAD_PCT", 1.20))
    return (buy_dex in high_fee_v2 or sell_dex in high_fee_v2) and float(spread_pct) <= min_spread


def emergency_stop_active() -> bool:
    return bool(getattr(config, "EMERGENCY_STOP", True))


def is_effective_emergency_stop(
    user_settings: Optional[Dict[str, Any]] = None,
    mode: Optional[str] = None,
) -> bool:
    """Resolve effective emergency stop status respecting per-user isolation and fail-closed defaults.

    - Fail-closed if user_settings or explicit 'emergency_stop' setting is missing.
    - When an authenticated user has explicitly configured their per-user emergency_stop
      (e.g., via POST /api/emergency-stop or POST /api/settings), that per-user state governs
      both MOCK and LIVE/TESTNET execution even when global config.EMERGENCY_STOP booted True.
    """
    if not user_settings or "emergency_stop" not in user_settings:
        return True
    return bool(user_settings.get("emergency_stop", True))


def _resolve_user_max_trade_amount(user_settings: Optional[Dict[str, Any]] = None) -> float:
    """Resolve effective trade notional ceiling capped by config.MAX_TRADE_AMOUNT."""
    global_max = float(getattr(config, "MAX_TRADE_AMOUNT", 20.0))
    if user_settings and user_settings.get("max_trade_amount") is not None:
        try:
            umax = float(user_settings["max_trade_amount"])
            if umax > 0:
                return min(global_max, umax)
        except (TypeError, ValueError):
            pass
    return global_max


def _resolve_user_max_daily_loss(user_settings: Optional[Dict[str, Any]] = None) -> float:
    """Resolve effective daily loss ceiling capped by config.MAX_DAILY_LOSS_USDT."""
    global_max = float(getattr(config, "MAX_DAILY_LOSS_USDT", 10.0))
    if user_settings and user_settings.get("max_daily_loss") is not None:
        try:
            uloss = float(user_settings["max_daily_loss"])
            if uloss > 0:
                return min(global_max, uloss)
        except (TypeError, ValueError):
            pass
    return global_max


def daily_loss_limit_reached(user_id: Optional[int] = None, mode: str = "LIVE") -> bool:
    """Evaluate per-user daily net loss breaker strictly scoped by user_id and mode.

    Fails closed (returns True) when user_id is missing or invalid.
    LIVE/TESTNET uses immutable risk_ledger; MOCK uses simulated trades in trades table.
    """
    if user_id is None:
        try:
            from flask import g
            if hasattr(g, "user_id") and isinstance(g.user_id, int):
                user_id = g.user_id
        except Exception:
            pass
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        return True

    try:
        user_settings = load_all_bot_settings(user_id=user_id) or {}
    except Exception:
        user_settings = {}
    limit = _resolve_user_max_daily_loss(user_settings)
    mode_upper = str(mode or "LIVE").upper()
    query_mode = "MOCK" if mode_upper == "MOCK" else "LIVE"
    daily_profit = get_today_live_profit(user_id=user_id, mode=query_mode)
    return limit >= 0 and daily_profit <= -limit


def _skip(reason: str, **details) -> Dict[str, Any]:
    print(f"[DEX ARBITRAGE] SKIP: {reason}", flush=True)
    is_insufficient = "INSUFFICIENT BALANCE" in reason
    status = "INSUFFICIENT BALANCE" if is_insufficient else "TRADE SKIPPED"
    res = {
        "success": False,
        "status": status,
        "skip_reason": reason,
        "message": reason,
    }
    res.update(details)
    return res


def get_dex_fee_fraction(fee_pct: Optional[float] = None) -> float:
    """Convert fee percentage (e.g. 0.30 for 0.3%) to decimal fraction (0.003).
    
    Guarantees:
    - 0.3% is 0.003 decimal fraction.
    - If passed 0.3 or 0.30, returns 0.003.
    - If passed 0.003, returns 0.003 (does not divide twice).
    """
    pct = float(fee_pct if fee_pct is not None else getattr(config, "DEX_PROTOCOL_FEE_PCT", 0.30))
    return (pct / 100.0) if pct >= 0.01 else pct


def calculate_dex_swap_fee_usd(amount_in_usd: float, fee_pct: Optional[float] = None) -> float:
    """Calculate single-swap DEX protocol fee in USD.
    
    Formula:
    fee_usd = amount_in_usd * fee_fraction
    Example ($5 trade):
    $5.00 * 0.003 = $0.0150 per swap leg.
    """
    if amount_in_usd <= 0:
        return 0.0
    return amount_in_usd * get_dex_fee_fraction(fee_pct)


def calculate_two_leg_dex_fees_usd(
    amount_in_usd: float,
    leg2_amount_usd: Optional[float] = None,
    fee_pct: Optional[float] = None
) -> Dict[str, float]:
    """Calculate complete DEX protocol fees across both swap legs for atomic arbitrage.
    
    Leg 1 (Buy Leg): amount_in_usd * fee_fraction (e.g. $5 * 0.003 = $0.015)
    Leg 2 (Sell Leg): leg2_amount_usd * fee_fraction (e.g. ~$5.07 * 0.003 = ~$0.0152)
    Total: Leg 1 + Leg 2 (e.g. $0.015 + $0.0152 = ~$0.0302)
    """
    fee_fraction = get_dex_fee_fraction(fee_pct)
    pct = fee_fraction * 100.0

    leg1_fee = amount_in_usd * fee_fraction
    leg2_base = leg2_amount_usd if (leg2_amount_usd is not None and leg2_amount_usd > 0) else amount_in_usd
    leg2_fee = leg2_base * fee_fraction
    total_fee = leg1_fee + leg2_fee

    return {
        "fee_pct": round(pct, 2),
        "fee_fraction": fee_fraction,
        "fee_leg1_usd": round(leg1_fee, 6),
        "fee_leg2_usd": round(leg2_fee, 6),
        "total_dex_fees_usd": round(total_fee, 6),
    }


def calculate_dynamic_trade_amount(
    available_balance: float,
    requested_amount: Optional[float] = None,
    safe_pct: float = 0.95,
    *,
    max_trade_amount: Optional[float] = None,
) -> float:
    """Calculate the maximum safe trade amount dynamically from available balance.
    
    Supports ANY positive available token balance (e.g. 0.01, 0.05, 0.1, 0.2, 1.5, 10.0 USDT/USDC)
    without requiring a fixed $1.00, $5.00, or any other minimum balance.
    If available_balance <= 0.0, returns 0.0.
    If available_balance > 0.0:
      - If requested_amount is between min_trade <= requested_amount <= available_balance, uses requested_amount.
      - Else: calculates safe trade amount dynamically as safe_pct (default 95%) of available balance,
        floored to 4 decimal places.
      - Clamped to MAX_TRADE_AMOUNT (or tighter per-user max_trade_amount).
    """
    min_trade = float(getattr(config, "MIN_TRADE_AMOUNT", 0.0001))
    if available_balance < min_trade:
        return 0.0

    if requested_amount is not None and min_trade <= requested_amount <= available_balance:
        safe_amt = requested_amount
    else:
        safe_amt = available_balance * safe_pct

    # Floor to 4 decimal places to support micro-balances (e.g. 0.0095 on a $0.01 balance, 0.0475 on a $0.05 balance)
    # while strictly ensuring wallet balance is never exceeded
    safe_amt = math.floor(safe_amt * 10000.0) / 10000.0
    max_cap = float(getattr(config, "MAX_TRADE_AMOUNT", 20.0))
    if max_trade_amount is not None and float(max_trade_amount) > 0:
        max_cap = min(max_cap, float(max_trade_amount))
    safe_amt = min(safe_amt, max_cap)
    if safe_amt < min_trade and available_balance >= min_trade:
        safe_amt = min_trade
    return max(0.0, safe_amt)


def compute_required_net_profit_usdt(
    trade_amount_usdt: float,
    *,
    user_settings: Optional[Dict[str, Any]] = None,
    trading_mode: Optional[str] = None,
    min_profit_pct: Optional[float] = None,
) -> float:
    """Return dynamic required net profit in USDT: max(LIVE_MIN_NET_PROFIT_USDT, trade_amount * (MIN_NET_PROFIT_PCT / 100))."""
    amt = max(0.0, float(trade_amount_usdt or 0.0))
    eff_mode = str(
        trading_mode
        or ((user_settings or {}).get("trading_mode") if isinstance(user_settings, dict) else "")
        or getattr(config, "TRADING_MODE", "MOCK")
    ).upper()
    pct = float(min_profit_pct) if min_profit_pct is not None else None
    if pct is None and isinstance(user_settings, dict):
        for k in ("min_net_profit_pct", "min_profit_pct"):
            if user_settings.get(k) is not None:
                try:
                    parsed = float(user_settings[k])
                    if math.isfinite(parsed) and parsed >= 0.0:
                        pct = parsed
                        break
                except (TypeError, ValueError):
                    pass
    if pct is None:
        pct = float(getattr(config, "MIN_NET_PROFIT_PCT", 0.003))

    min_cfg = float(getattr(config, "MIN_PROFIT_USDT", 0.0003))
    live_cfg = float(getattr(config, "LIVE_MIN_NET_PROFIT_USDT", 0.0003))
    abs_floor = max(live_cfg, min_cfg) if eff_mode in ("LIVE", "TESTNET") else min_cfg
    if isinstance(user_settings, dict) and user_settings.get("min_profit") is not None:
        try:
            u_min = float(user_settings["min_profit"])
            if math.isfinite(u_min) and u_min >= 0.0:
                abs_floor = max(abs_floor, u_min) if eff_mode in ("LIVE", "TESTNET") else u_min
        except (TypeError, ValueError):
            pass
    scaled_margin = amt * (max(0.0, pct) / 100.0)
    return round(max(abs_floor, scaled_margin), 6)


# ============================================================
# MARKET SCANNER & PROFITABILITY GATES
# ============================================================

def enrich_dex_prices_for_chain(
    chain_id: int,
    active_symbol: str,
    prices: Optional[Dict[str, float]] = None,
    reserves: Optional[Dict[str, Dict[str, Any]]] = None,
    quotes_by_pair: Optional[Dict[str, Dict[str, Dict[str, Any]]]] = None,
    alt_fetch_amount: float = 10.0,
    trading_mode: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """Build complete dex_prices covering every configured DEX on chain_id.

    Each DEX entry carries:
      - status: 'ACTIVE' (has pool on active_symbol), 'ALT_PAIR' (pool on another supported pair), or 'NO_POOL'
      - available_pair: pair string for the returned quote
      - spot_price, base_reserve, quote_reserve, source, router, factory
    """
    prices = prices or {}
    reserves = reserves or {}
    quotes_by_pair = dict(quotes_by_pair or {})
    chain_info = config.CHAIN_REGISTRY.get(chain_id, {})
    chain_dexes = list(chain_info.get("dexes") or [])
    routers = chain_info.get("routers") or {}
    factories = chain_info.get("factories") or {}
    supported_pairs = list(chain_info.get("supported_pairs") or chain_info.get("pairs") or [])

    ordered_dexes = chain_dexes + [d for d in prices.keys() if d not in chain_dexes]
    out: Dict[str, Dict[str, Any]] = {}
    missing_dexes: List[str] = []

    def _build_dex_price_entry(
        dex: str,
        status: str,
        avail_pair: str,
        spot_v: float,
        src_dict: Dict[str, Any],
    ) -> Dict[str, Any]:
        is_v3 = bool(src_dict.get("is_v3") or config.is_v3_dex(dex, chain_id=chain_id))
        dyn_fee = bool(
            src_dict.get("is_dynamic_fee")
            or ((config.get_v3_protocol_config(dex, chain_id=chain_id) or {}).get("is_dynamic_fee"))
        ) if is_v3 else False
        default_fee = float(getattr(config, "DEX_PROTOCOL_FEE_PCT", 0.30)) if is_v3 else config.get_v2_fee_pct(dex, chain_id=chain_id)
        fee_pct_v = float(src_dict.get("fee_pct")) if src_dict.get("fee_pct") is not None else default_fee
        fee_bps_v = int(src_dict.get("fee_tier_bps") or (round(fee_pct_v * 100) if is_v3 else config.get_v2_fee_bps(dex, chain_id=chain_id)))
        fee_label_v = str(src_dict.get("fee_label") or ("V3 DYNAMIC" if dyn_fee else (f"V3 {fee_pct_v:.2f}%" if is_v3 else f"V2 {fee_pct_v:.2f}%")))
        unavailable_labels = chain_info.get("unavailable_dex_labels") or {}
        na_reason = str(src_dict.get("na_reason") or (unavailable_labels.get(dex, "") if status == "NO_POOL" else ""))
        adapter_ok = bool(src_dict.get("v3_adapter_configured") or config.is_v3_adapter_configured(dex, chain_id=chain_id)) if is_v3 else True
        exec_st = src_dict.get("execution_status") or ("EXECUTABLE" if adapter_ok else "QUOTE_ONLY")
        return {
            "dex": dex,
            "label": dex.replace("_", " "),
            "status": status,
            "status_label": na_reason or status,
            "na_reason": na_reason,
            "available_pair": avail_pair,
            "spot_price": round(spot_v, 6 if spot_v < 10.0 else 4) if spot_v > 0 else 0.0,
            "base_reserve": float(src_dict.get("base_reserve", 0.0)),
            "quote_reserve": float(src_dict.get("quote_reserve", 0.0)),
            "pool_address": str(src_dict.get("pool_address") or ""),
            "pool_liquidity": int(src_dict.get("pool_liquidity") or 0),
            "pool_base_reserve": float(src_dict.get("pool_base_reserve", 0.0) or 0.0),
            "pool_quote_reserve": float(src_dict.get("pool_quote_reserve", 0.0) or 0.0),
            "pool_tvl_usd": float(src_dict.get("pool_tvl_usd", 0.0) or 0.0),
            "source": src_dict.get("source", "rpc" if status != "NO_POOL" else "unavailable"),
            "router": src_dict.get("router") or routers.get(dex, ""),
            "factory": factories.get(dex, ""),
            "is_v3": is_v3,
            "fee_pct": fee_pct_v,
            "fee_tier_bps": fee_bps_v,
            "is_dynamic_fee": dyn_fee,
            "fee_label": fee_label_v,
            "v3_adapter_configured": adapter_ok,
            "execution_status": exec_st,
        }

    for dex in ordered_dexes:
        r_item = reserves.get(dex) or {}
        spot_v = float(prices.get(dex, 0.0) or 0.0)
        if spot_v > 0:
            out[dex] = _build_dex_price_entry(dex, "ACTIVE", active_symbol, spot_v, r_item)
        else:
            missing_dexes.append(dex)

    # Check alt pairs for any configured DEX absent from active_symbol
    alt_pairs = [p for p in supported_pairs if p != active_symbol and "/" in p]
    if missing_dexes and alt_pairs:
        for alt_p in alt_pairs:
            still_missing = [d for d in missing_dexes if d not in out]
            if not still_missing:
                break
            if alt_p not in quotes_by_pair:
                ps = alt_p.split("/")
                try:
                    if trading_mode is not None:
                        fetched = get_all_dex_quotes(alt_fetch_amount, ps[0], ps[1], chain_id=chain_id, trading_mode=trading_mode)
                    else:
                        fetched = get_all_dex_quotes(alt_fetch_amount, ps[0], ps[1], chain_id=chain_id)
                except Exception:
                    fetched = {}
                quotes_by_pair[alt_p] = fetched or {}

            pair_q_map = quotes_by_pair.get(alt_p) or {}
            for dex in still_missing:
                q = pair_q_map.get(dex)
                if not isinstance(q, dict):
                    continue
                alt_spot = float(q.get("spot_price", 0.0) or 0.0)
                if alt_spot > 0:
                    out[dex] = _build_dex_price_entry(dex, "ALT_PAIR", alt_p, alt_spot, q)

    for dex in missing_dexes:
        if dex not in out:
            out[dex] = _build_dex_price_entry(dex, "NO_POOL", "", 0.0, {"source": "unavailable"})

    return {d: out[d] for d in ordered_dexes if d in out}


def _resolve_eth_ref_price(chain_id_val: int, prices: Optional[Dict[str, float]] = None, base_sym: str = "WETH") -> float:
    """Resolve ETH USD reference price for accurate L2 gas USD conversion (including non-ETH pairs like USDC/USDT)."""
    if base_sym.upper() in ("WETH", "ETH") and prices:
        vals = [float(v) for v in prices.values() if v and float(v) > 10.0]
        if vals:
            return sum(vals) / len(vals)
    try:
        from dex_engine import _last_uniswap_spot_by_chain, _last_uniswap_spot
        cached = float(_last_uniswap_spot_by_chain.get(chain_id_val) or _last_uniswap_spot or 3000.0)
        return cached if cached > 10.0 else 3000.0
    except Exception:
        return 3000.0


def _evaluate_single_pair(
    base_sym: str,
    quote_sym: str,
    active_symbol: str,
    trade_amount: float,
    chain_id_val: int,
    chain_name_val: str,
    chain_label_val: str,
    mode: str,
    global_mode: str,
    router_reason: str = "",
    is_routers_valid: bool = True,
    eth_ref_price: Optional[float] = None,
    max_trade_amount: Optional[float] = None,
    pre_fetched_quotes: Optional[Dict[str, Dict[str, Any]]] = None,
    user_settings: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Evaluate all pairwise (buy_dex, sell_dex) routes for one token pair."""
    if isinstance(pre_fetched_quotes, dict) and pre_fetched_quotes:
        quotes = pre_fetched_quotes
    else:
        try:
            if mode != global_mode:
                quotes = get_all_dex_quotes(trade_amount, base_sym, quote_sym, chain_id=chain_id_val, trading_mode=mode)
            else:
                quotes = get_all_dex_quotes(trade_amount, base_sym, quote_sym, chain_id=chain_id_val)
        except Exception as exc:
            print(f"[DEX ARBITRAGE] Failed to fetch DEX quotes for {active_symbol}: {exc}", flush=True)
            return None

    quotes_map = quotes if isinstance(quotes, dict) else {}
    if quotes_map:
        with _EVENT_QUOTE_LOCK:
            existing_pair_q = dict(_IN_MEMORY_PAIR_QUOTES.get((chain_id_val, active_symbol)) or {})
            existing_pair_q.update({k: dict(v) for k, v in quotes_map.items() if isinstance(v, dict)})
            _IN_MEMORY_PAIR_QUOTES[(chain_id_val, active_symbol)] = existing_pair_q
    if len(quotes_map) < 2:
        reason_msg = router_reason if not is_routers_valid else f"No executable DEX route found for {active_symbol}."
        chain_routers_map = config.CHAIN_REGISTRY.get(chain_id_val, {}).get("routers", {})
        chain_factories_map = config.CHAIN_REGISTRY.get(chain_id_val, {}).get("factories", {})
        partial_prices = {dex_name: q["spot_price"] for dex_name, q in quotes_map.items()}
        partial_reserves = {
            dex_name: {
                "base_reserve": q["base_reserve"],
                "quote_reserve": q["quote_reserve"],
                "source": q.get("source", "rpc"),
            }
            for dex_name, q in quotes_map.items()
        }
        partial_dex_prices = {
            dex_name: {
                "dex": dex_name,
                "label": dex_name.replace("_", " "),
                "status": "ACTIVE",
                "available_pair": active_symbol,
                "spot_price": round(float(q.get("spot_price", 0.0)), 6 if float(q.get("spot_price", 0.0)) < 10.0 else 4),
                "base_reserve": float(q.get("base_reserve", 0.0)),
                "quote_reserve": float(q.get("quote_reserve", 0.0)),
                "source": q.get("source", "rpc"),
                "router": (chain_routers_map or {}).get(dex_name, ""),
                "factory": (chain_factories_map or {}).get(dex_name, ""),
            }
            for dex_name, q in quotes_map.items()
        }
        return {
            "success": False,
            "arbitrage_available": False,
            "status": "ARBITRAGE_UNAVAILABLE",
            "message": reason_msg,
            "skip_reason": reason_msg,
            "token_pair": active_symbol,
            "chain_id": chain_id_val,
            "chain_name": chain_name_val,
            "chain_label": chain_label_val,
            "routes": [],
            "opportunities": [],
            "top_opportunities": [],
            "best_route": None,
            "is_profitable": False,
            "net_profit_usdt": 0.0,
            "prices": partial_prices,
            "dex_prices": partial_dex_prices,
            "reserves": partial_reserves,
            "source": "unknown",
            "trading_mode": mode,
            "is_simulated": True,
            "gas_mode": "MOCK_SIMULATION" if mode == "MOCK" else "LIVE_ONCHAIN",
            "includes_l1_fee": bool(mode != "MOCK"),
            "timestamp": utc_now_ms(),
            "timestamp_utc": utc_now_iso(),
        }

    prices = {}
    reserves = {}
    default_fee_pct = float(getattr(config, "DEX_PROTOCOL_FEE_PCT", 0.30))
    for dex_name, q in quotes.items():
        is_v3_dex = bool(q.get("is_v3") or config.is_v3_dex(dex_name, chain_id=chain_id_val))
        q_fee_pct = float(q.get("fee_pct")) if q.get("fee_pct") is not None else default_fee_pct
        q_fee_bps = int(q.get("fee_tier_bps") or round(q_fee_pct * 100))
        q_adapter_ok = bool(
            q.get("v3_adapter_configured")
            or is_v3_execution_ready(dex_name, chain_id=chain_id_val, user_settings=user_settings)
        ) if is_v3_dex else True
        q_exec_st = q.get("execution_status") or ("EXECUTABLE" if q_adapter_ok else "QUOTE_ONLY")
        if is_v3_dex and q_exec_st == "QUOTE_ONLY" and is_v3_execution_ready(dex_name, chain_id=chain_id_val, user_settings=user_settings):
            q_exec_st = "EXECUTABLE"
            q_adapter_ok = True
        prices[dex_name] = q["spot_price"]
        reserves[dex_name] = {
            "base_reserve": q["base_reserve"],
            "quote_reserve": q["quote_reserve"],
            "pool_address": str(q.get("pool_address") or ""),
            "pool_liquidity": int(q.get("pool_liquidity") or 0),
            "pool_base_reserve": float(q.get("pool_base_reserve", 0.0) or 0.0),
            "pool_quote_reserve": float(q.get("pool_quote_reserve", 0.0) or 0.0),
            "pool_tvl_usd": float(resolve_quote_pool_liquidity_usd(q) or 0.0),
            "source": q.get("source", "rpc"),
            "is_v3": is_v3_dex,
            "fee_pct": q_fee_pct,
            "fee_tier_bps": q_fee_bps,
            "is_dynamic_fee": bool(q.get("is_dynamic_fee") or ((config.get_v3_protocol_config(dex_name, chain_id=chain_id_val) or {}).get("is_dynamic_fee"))) if is_v3_dex else False,
            "fee_label": str(q.get("fee_label") or ("V3 DYNAMIC" if (is_v3_dex and (q.get("is_dynamic_fee") or ((config.get_v3_protocol_config(dex_name, chain_id=chain_id_val) or {}).get("is_dynamic_fee")))) else (f"V3 {q_fee_pct:.2f}%" if is_v3_dex else f"V2 {q_fee_pct:.2f}%"))),
            "v3_adapter_configured": q_adapter_ok,
            "execution_status": q_exec_st,
        }
    chain_routers_map = chain_entry.get("routers") if "chain_entry" in locals() else config.CHAIN_REGISTRY.get(chain_id_val, {}).get("routers", {})
    chain_factories_map = config.CHAIN_REGISTRY.get(chain_id_val, {}).get("factories", {})
    chain_dex_order = list(config.CHAIN_REGISTRY.get(chain_id_val, {}).get("dexes") or [])
    ordered_dex_names = chain_dex_order + [d for d in prices.keys() if d not in chain_dex_order]
    dex_prices = {
        dex_name: {
            "dex": dex_name,
            "label": dex_name.replace("_", " "),
            "status": "ACTIVE",
            "status_label": "ACTIVE",
            "na_reason": "",
            "available_pair": active_symbol,
            "spot_price": round(float(prices.get(dex_name, 0.0)), 6 if float(prices.get(dex_name, 0.0)) < 10.0 else 4),
            "base_reserve": float((reserves.get(dex_name) or {}).get("base_reserve", 0.0)),
            "quote_reserve": float((reserves.get(dex_name) or {}).get("quote_reserve", 0.0)),
            "pool_address": str((reserves.get(dex_name) or {}).get("pool_address") or ""),
            "pool_liquidity": int((reserves.get(dex_name) or {}).get("pool_liquidity") or 0),
            "pool_base_reserve": float((reserves.get(dex_name) or {}).get("pool_base_reserve", 0.0) or 0.0),
            "pool_quote_reserve": float((reserves.get(dex_name) or {}).get("pool_quote_reserve", 0.0) or 0.0),
            "pool_tvl_usd": float((reserves.get(dex_name) or {}).get("pool_tvl_usd", 0.0) or 0.0),
            "source": (reserves.get(dex_name) or {}).get("source", "rpc"),
            "router": (chain_routers_map or {}).get(dex_name, ""),
            "factory": (chain_factories_map or {}).get(dex_name, ""),
            "is_v3": bool((reserves.get(dex_name) or {}).get("is_v3")),
            "fee_pct": float((reserves.get(dex_name) or {}).get("fee_pct", default_fee_pct)),
            "fee_tier_bps": int((reserves.get(dex_name) or {}).get("fee_tier_bps", 3000)),
            "is_dynamic_fee": bool((reserves.get(dex_name) or {}).get("is_dynamic_fee", False)),
            "fee_label": str((reserves.get(dex_name) or {}).get("fee_label") or ""),
            "v3_adapter_configured": bool((reserves.get(dex_name) or {}).get("v3_adapter_configured", True)),
            "execution_status": (reserves.get(dex_name) or {}).get("execution_status", "EXECUTABLE"),
        }
        for dex_name in ordered_dex_names
        if dex_name in prices or dex_name in reserves
    }

    avg_eth_price = float(eth_ref_price) if (eth_ref_price and eth_ref_price > 10.0) else _resolve_eth_ref_price(chain_id_val, prices=prices, base_sym=base_sym)
    is_weth_quoted = quote_sym.upper() in ("WETH", "ETH")
    quote_usd_price = avg_eth_price if (is_weth_quoted and avg_eth_price > 0) else 1.0
    trade_amt_quote = (trade_amount / quote_usd_price) if quote_usd_price > 0 else trade_amount
    gas_info = estimate_arbitrage_gas_cost_usd(avg_eth_price, chain_id=chain_id_val)
    gas_price_gwei = gas_info["gas_price_gwei"]
    gas_cost_usdt = round(_effective_gas_cost_usd(gas_info.get("l2_gas_cost_usd", gas_info["gas_cost_usd"]), trade_amount, chain_id=chain_id_val, trading_mode=mode), 4)
    min_liq_usd = config.get_min_pool_liquidity_usd(user_settings)

    low_fee_v3_only = config.get_low_fee_v3_only(user_settings)
    chain_v3_count = len(config.CHAIN_REGISTRY.get(chain_id_val, {}).get("v3_protocols") or {})
    enforce_v3_only = bool(low_fee_v3_only and chain_v3_count >= 2)
    v3_route_quotes = {
        d: q for d, q in quotes.items()
        if not config.is_v2_dex_name(d, q, chain_id=chain_id_val)
    }
    route_quotes = v3_route_quotes if enforce_v3_only else quotes

    has_any_onchain = any(q.get("source") == "on-chain-rpc" for q in route_quotes.values())
    opportunities = []
    for buy_dex, buy_q in route_quotes.items():
        for sell_dex, sell_q in route_quotes.items():
            if buy_dex == sell_dex:
                continue
            # Never mix a live on-chain quote with a simulated-pool fallback on the same route
            if has_any_onchain and buy_q.get("source") != sell_q.get("source"):
                continue

            buy_spot = buy_q["spot_price"]
            sell_spot = sell_q["spot_price"]
            spread_usdt = sell_spot - buy_spot
            spread_pct = (spread_usdt / buy_spot) * 100.0 if buy_spot > 0 else 0.0
            if should_skip_high_fee_v2_route(buy_dex, sell_dex, spread_pct):
                continue

            price_dec = 4 if (buy_spot < 10.0 and sell_spot < 10.0) else 2

            buy_fee_pct = float(buy_q.get("fee_pct") if buy_q.get("fee_pct") is not None else default_fee_pct)
            sell_fee_pct = float(sell_q.get("fee_pct") if sell_q.get("fee_pct") is not None else default_fee_pct)
            buy_fee_bps = int(buy_q.get("fee_tier_bps") or round(buy_fee_pct * 100))
            sell_fee_bps = int(sell_q.get("fee_tier_bps") or round(sell_fee_pct * 100))
            is_v3_route = bool(
                buy_q.get("is_v3")
                or sell_q.get("is_v3")
                or config.is_v3_dex(buy_dex, chain_id=chain_id_val)
                or config.is_v3_dex(sell_dex, chain_id=chain_id_val)
            )
            buy_ready = (not config.is_v3_dex(buy_dex, chain_id=chain_id_val)) or is_v3_execution_ready(buy_dex, chain_id=chain_id_val, user_settings=user_settings)
            sell_ready = (not config.is_v3_dex(sell_dex, chain_id=chain_id_val)) or is_v3_execution_ready(sell_dex, chain_id=chain_id_val, user_settings=user_settings)
            route_exec_status = (
                "QUOTE_ONLY"
                if (
                    buy_q.get("execution_status") == "QUOTE_ONLY"
                    or sell_q.get("execution_status") == "QUOTE_ONLY"
                    or not buy_ready
                    or not sell_ready
                )
                else "EXECUTABLE"
            )
            # Upgrade QUOTE_ONLY to EXECUTABLE when V3 native contract/adapter is ready for this user/chain
            if (
                buy_ready and sell_ready
                and is_v3_route
                and config.resolve_chain_arbitrage_contract(chain_id=chain_id_val, user_settings=user_settings)
                and (buy_q.get("source") == "on-chain-rpc" or buy_q.get("execution_status") != "QUOTE_ONLY")
                and (sell_q.get("source") == "on-chain-rpc" or sell_q.get("execution_status") != "QUOTE_ONLY")
                and (buy_q.get("via_multicall3") or (buy_q.get("execution_status") != "QUOTE_ONLY" and sell_q.get("execution_status") != "QUOTE_ONLY"))
            ):
                route_exec_status = "EXECUTABLE"

            weth_bought = calculate_amount_out(
                amount_in=trade_amt_quote,
                reserve_in=buy_q["quote_reserve"],
                reserve_out=buy_q["base_reserve"],
                fee_pct=buy_fee_pct
            )
            if weth_bought <= 0:
                continue

            effective_buy_price = trade_amt_quote / weth_bought
            buy_price_impact = calculate_price_impact(
                trade_amt_quote,
                weth_bought,
                1.0 / buy_spot if buy_spot > 0 else 0
            )

            usdt_returned = calculate_amount_out(
                amount_in=weth_bought,
                reserve_in=sell_q["base_reserve"],
                reserve_out=sell_q["quote_reserve"],
                fee_pct=sell_fee_pct
            )
            if usdt_returned <= 0:
                continue

            effective_sell_price = usdt_returned / weth_bought
            sell_price_impact = calculate_price_impact(
                weth_bought,
                usdt_returned,
                sell_spot
            )

            gross_profit_usdt = (usdt_returned - trade_amt_quote) * quote_usd_price
            net_profit_usdt = gross_profit_usdt - gas_cost_usdt
            net_profit_percent = (net_profit_usdt / trade_amount) * 100.0
            min_output_leg2 = calculate_slippage_min_out(usdt_returned, config.SLIPPAGE_PCT)

            min_profit_threshold = 0.0
            limit_impact = float(getattr(config, "MAX_PRICE_IMPACT_PCT", 1.0))
            if config.is_chain_testnet(chain_id_val) or mode == "MOCK":
                limit_impact = max(limit_impact, 3.0)

            max_spread_cap = get_max_realistic_spread_pct(mode=mode)
            is_unrealistic_spread = bool(
                is_spread_capped_pair(active_symbol)
                and spread_pct > max_spread_cap
            )

            buy_pool_liq_usd = resolve_quote_pool_liquidity_usd(buy_q, quote_usd_price=quote_usd_price)
            sell_pool_liq_usd = resolve_quote_pool_liquidity_usd(sell_q, quote_usd_price=quote_usd_price)
            is_illiquid_pool = bool(
                min_liq_usd > 0.0
                and (
                    (buy_pool_liq_usd is not None and buy_pool_liq_usd < min_liq_usd)
                    or (sell_pool_liq_usd is not None and sell_pool_liq_usd < min_liq_usd)
                )
            )
            min_seen_liq = min(
                [v for v in (buy_pool_liq_usd, sell_pool_liq_usd) if v is not None] or [0.0]
            )

            is_profitable = (
                not is_unrealistic_spread
                and not is_illiquid_pool
                and net_profit_usdt > 0.0
                and net_profit_percent > 0.0
                and buy_price_impact <= limit_impact
                and sell_price_impact <= limit_impact
                and gas_info.get("is_gas_acceptable", True)
            )

            route_source = "on-chain-rpc" if (buy_q.get("source") == "on-chain-rpc" and sell_q.get("source") == "on-chain-rpc") else "simulated-pool"
            is_simulated = bool(mode == "MOCK" or route_source != "on-chain-rpc")
            gas_mode = "MOCK_SIMULATION" if mode == "MOCK" else "LIVE_ONCHAIN"
            cap_for_opt = float(max_trade_amount if max_trade_amount is not None else getattr(config, "MAX_TRADE_AMOUNT", 20.0))
            opt_size = estimate_optimal_trade_amount(
                buy_q=buy_q,
                sell_q=sell_q,
                max_trade_amount=cap_for_opt,
                gas_cost_usdt=gas_cost_usdt,
                max_impact_pct=limit_impact,
            )
            two_leg_fees_usdt = (trade_amount * get_dex_fee_fraction(buy_fee_pct)) + (trade_amount * get_dex_fee_fraction(sell_fee_pct))

            opp = {
                "buy_dex": buy_dex,
                "sell_dex": sell_dex,
                "token_pair": active_symbol,
                "funding_token": ("USDC/USDT" if is_weth_quoted else quote_sym),
                "requires_weth_balance": False,
                "routed_via_stablecoin": bool(is_weth_quoted),
                "chain_id": chain_id_val,
                "chain_name": chain_name_val,
                "chain_label": chain_label_val,
                "amount_in": trade_amount,
                "optimal_trade_amount": opt_size["optimal_trade_amount"],
                "recommended_amount_usdt": opt_size["recommended_amount_usdt"],
                "optimal_net_profit_usdt": opt_size["optimal_net_profit_usdt"],
                "weth_amount": round(weth_bought, 6),
                "buy_price": round(buy_spot, price_dec),
                "sell_price": round(sell_spot, price_dec),
                "effective_buy_price": round(effective_buy_price, price_dec),
                "effective_sell_price": round(effective_sell_price, price_dec),
                "eth_price_usdt": round(avg_eth_price, 2),
                "gross_return_usdt": round(usdt_returned, 4),
                "gross_profit_usdt": round(gross_profit_usdt, 4),
                "gas_cost_usdt": round(gas_cost_usdt, 4),
                "gas_price_gwei": gas_price_gwei,
                "dex_fees_usdt": round(two_leg_fees_usdt, 4),
                "buy_fee_pct": round(buy_fee_pct, 4),
                "sell_fee_pct": round(sell_fee_pct, 4),
                "buy_fee_tier_bps": buy_fee_bps,
                "sell_fee_tier_bps": sell_fee_bps,
                "buy_router_type": config.get_dex_router_type(buy_dex, chain_id=chain_id_val),
                "sell_router_type": config.get_dex_router_type(sell_dex, chain_id=chain_id_val),
                "is_v3_route": is_v3_route,
                "execution_status": route_exec_status,
                "safety_margin_usdt": round(float(getattr(config, "SAFETY_MARGIN_USDT", 0.0003)), 4),
                "net_profit_usdt": round(net_profit_usdt, 4),
                "net_profit_percent": round(net_profit_percent, 2),
                "roi_pct": round(net_profit_percent, 2),
                "spread_usdt": round(spread_usdt, price_dec),
                "spread_pct": round(spread_pct, 2),
                "buy_price_impact_pct": round(buy_price_impact, 3),
                "sell_price_impact_pct": round(sell_price_impact, 3),
                "max_price_impact_pct": max(buy_price_impact, sell_price_impact),
                "min_output_usdt": round(min_output_leg2, 4),
                "slippage_pct": config.SLIPPAGE_PCT,
                "min_profit_threshold": round(min_profit_threshold, 6),
                "is_gas_acceptable": gas_info.get("is_gas_acceptable", True),
                "is_profitable": is_profitable,
                "unrealistic_spread_guard": is_unrealistic_spread,
                "buy_pool_liquidity_usd": buy_pool_liq_usd,
                "sell_pool_liquidity_usd": sell_pool_liq_usd,
                "min_pool_liquidity_usd": round(min_liq_usd, 2),
                "is_illiquid": is_illiquid_pool,
                "profitability_status": (
                    "UNREALISTIC_SPREAD_GUARD"
                    if is_unrealistic_spread
                    else (
                        "PRICE_IMPACT_EXCEEDED"
                        if (buy_price_impact > limit_impact or sell_price_impact > limit_impact)
                        else (
                            "ILLIQUID"
                            if is_illiquid_pool
                            else (
                                "PROFITABLE"
                                if is_profitable
                                else ("UNPROFITABLE_NEGATIVE_NET" if net_profit_usdt <= 0 else "BELOW_MIN_PROFIT")
                            )
                        )
                    )
                ),
                "skip_reason": (
                    f"UNREALISTIC_SPREAD_GUARD: Spread {spread_pct:.2f}% exceeds {max_spread_cap:.1f}% max cap on {active_symbol}."
                    if is_unrealistic_spread
                    else (
                        f"ILLIQUID: Pool liquidity (${min_seen_liq:.2f}) below MIN_POOL_LIQUIDITY_USD (${min_liq_usd:.2f})."
                        if is_illiquid_pool
                        else ""
                    )
                ),
                "is_estimate": True,
                "source": route_source,
                "trading_mode": mode,
                "is_simulated": is_simulated,
                "gas_mode": gas_mode,
                "includes_l1_fee": bool(mode != "MOCK"),
                "timestamp": utc_now_ms(),
                "timestamp_utc": utc_now_iso(),
            }
            opportunities.append(opp)

    if not opportunities:
        dex_keys = list(v3_route_quotes.keys()) if enforce_v3_only else list(quotes.keys())
        if enforce_v3_only and len(dex_keys) < 2:
            ref_q = next(iter(v3_route_quotes.values()), next(iter(quotes.values()), {}))
            ref_px = float((ref_q or {}).get("spot_price") or 0.0)
            pdec_fb = 4 if (0.0 < ref_px < 10.0) else 2
            ref_liq = resolve_quote_pool_liquidity_usd(ref_q)
            opportunities.append({
                "buy_dex": "",
                "sell_dex": "",
                "execution_status": "NO_V3_ROUTE",
                "no_v3_route": True,
                "token_pair": active_symbol,
                "funding_token": ("USDC/USDT" if is_weth_quoted else quote_sym),
                "requires_weth_balance": False,
                "routed_via_stablecoin": bool(is_weth_quoted),
                "chain_id": chain_id_val,
                "chain_name": chain_name_val,
                "chain_label": chain_label_val,
                "amount_in": trade_amount,
                "weth_amount": 0.0,
                "buy_price": round(ref_px, pdec_fb),
                "sell_price": round(ref_px, pdec_fb),
                "effective_buy_price": round(ref_px, pdec_fb),
                "effective_sell_price": round(ref_px, pdec_fb),
                "eth_price_usdt": round(avg_eth_price, 2),
                "gross_return_usdt": round(trade_amount, 4),
                "gross_profit_usdt": 0.0,
                "gas_cost_usdt": round(gas_cost_usdt, 4),
                "gas_price_gwei": gas_price_gwei,
                "dex_fees_usdt": 0.0,
                "net_profit_usdt": round(-gas_cost_usdt, 4),
                "net_profit_percent": round((-gas_cost_usdt / trade_amount) * 100.0, 2) if trade_amount > 0 else 0.0,
                "spread_usdt": 0.0,
                "spread_pct": 0.0,
                "buy_price_impact_pct": 0.0,
                "sell_price_impact_pct": 0.0,
                "max_price_impact_pct": 0.0,
                "min_output_usdt": round(trade_amount, 4),
                "slippage_pct": config.SLIPPAGE_PCT,
                "min_profit_threshold": 0.0,
                "is_gas_acceptable": gas_info.get("is_gas_acceptable", True),
                "is_profitable": False,
                "buy_pool_liquidity_usd": ref_liq,
                "sell_pool_liquidity_usd": ref_liq,
                "min_pool_liquidity_usd": round(min_liq_usd, 2),
                "is_illiquid": True,
                "profitability_status": "NO_V3_ROUTE",
                "skip_reason": f"NO_V3_ROUTE: {active_symbol} lacks two liquid V3 pools.",
                "is_v3_route": True,
                "source": str((ref_q or {}).get("source") or "on-chain-rpc"),
                "trading_mode": mode,
                "is_simulated": bool(mode == "MOCK"),
                "gas_mode": "MOCK_SIMULATION" if mode == "MOCK" else "LIVE_ONCHAIN",
                "includes_l1_fee": bool(mode != "MOCK"),
                "timestamp": utc_now_ms(),
                "timestamp_utc": utc_now_iso(),
            })
        else:
            d1 = dex_keys[0]
            d2 = dex_keys[1] if len(dex_keys) > 1 else d1
            d1_src = quotes.get(d1, {}).get("source", "simulated-pool")
            d2_src = quotes.get(d2, {}).get("source", "simulated-pool")
            fallback_source = "on-chain-rpc" if (d1_src == "on-chain-rpc" and d2_src == "on-chain-rpc") else "simulated-pool"
            fallback_exec_status = (
                "QUOTE_ONLY"
                if (
                    (quotes.get(d1) or {}).get("execution_status") == "QUOTE_ONLY"
                    or (quotes.get(d2) or {}).get("execution_status") == "QUOTE_ONLY"
                    or (config.is_v3_dex(d1, chain_id=chain_id_val) and not is_v3_execution_ready(d1, chain_id=chain_id_val, user_settings=user_settings))
                    or (config.is_v3_dex(d2, chain_id=chain_id_val) and not is_v3_execution_ready(d2, chain_id=chain_id_val, user_settings=user_settings))
                )
                else "EXECUTABLE"
            )
            d1_liq = resolve_quote_pool_liquidity_usd(quotes.get(d1))
            d2_liq = resolve_quote_pool_liquidity_usd(quotes.get(d2))
            fb_illiquid = bool(
                min_liq_usd > 0.0
                and (
                    (d1_liq is not None and d1_liq < min_liq_usd)
                    or (d2_liq is not None and d2_liq < min_liq_usd)
                )
            )
            opportunities.append({
                "buy_dex": d1,
                "sell_dex": d2,
                "execution_status": fallback_exec_status,
                "token_pair": active_symbol,
                "chain_id": chain_id_val,
                "chain_name": chain_name_val,
                "chain_label": chain_label_val,
                "amount_in": trade_amount,
                "weth_amount": round(trade_amount / (quotes[d1]["spot_price"] or 3000.0), 6),
                "buy_price": round(quotes[d1]["spot_price"], 2),
                "sell_price": round(quotes[d2]["spot_price"], 2),
                "effective_buy_price": round(quotes[d1]["spot_price"], 2),
                "effective_sell_price": round(quotes[d2]["spot_price"], 2),
                "eth_price_usdt": round(avg_eth_price, 2),
                "gross_return_usdt": round(trade_amount, 4),
                "gross_profit_usdt": 0.0,
                "gas_cost_usdt": round(gas_cost_usdt, 4),
                "gas_price_gwei": gas_price_gwei,
                "net_profit_usdt": round(-gas_cost_usdt, 4),
                "net_profit_percent": round((-gas_cost_usdt / trade_amount) * 100.0, 2),
                "spread_usdt": round(quotes[d2]["spot_price"] - quotes[d1]["spot_price"], 2),
                "spread_pct": 0.0,
                "buy_price_impact_pct": 0.0,
                "sell_price_impact_pct": 0.0,
                "max_price_impact_pct": 0.0,
                "min_output_usdt": round(trade_amount, 4),
                "slippage_pct": config.SLIPPAGE_PCT,
                "min_profit_threshold": 0.0,
                "is_gas_acceptable": gas_info.get("is_gas_acceptable", True),
                "is_profitable": False,
                "buy_pool_liquidity_usd": d1_liq,
                "sell_pool_liquidity_usd": d2_liq,
                "min_pool_liquidity_usd": round(min_liq_usd, 2),
                "is_illiquid": fb_illiquid,
                "profitability_status": "ILLIQUID" if fb_illiquid else "NO_PROFITABLE_SPREAD",
                "source": fallback_source,
                "trading_mode": mode,
                "is_simulated": bool(mode == "MOCK" or fallback_source != "on-chain-rpc"),
                "gas_mode": "MOCK_SIMULATION" if mode == "MOCK" else "LIVE_ONCHAIN",
                "includes_l1_fee": bool(mode != "MOCK"),
                "timestamp": utc_now_ms(),
                "timestamp_utc": utc_now_iso(),
            })

    def _verify_live_v3_opp_onchain(opp: Dict[str, Any]) -> None:
        if (
            mode != "LIVE"
            or "Mock" in type(get_all_dex_quotes).__name__
            or opp.get("source") != "on-chain-rpc"
            or not opp.get("is_v3_route")
            or opp.get("is_illiquid")
            or opp.get("unrealistic_spread_guard")
            or opp.get("profitability_status") == "NO_V3_ROUTE"
        ):
            return
        try:
            import live_executor as _le_mod
            q_res = _le_mod.quote_two_leg_onchain_exact(
                chain_id=chain_id_val,
                buy_dex=str(opp.get("buy_dex") or ""),
                sell_dex=str(opp.get("sell_dex") or ""),
                base_sym=base_sym,
                quote_sym=quote_sym,
                amount_in=float(opp.get("amount_in") or trade_amount),
                buy_fee_bps=int(opp.get("buy_fee_tier_bps") or 500),
                sell_fee_bps=int(opp.get("sell_fee_tier_bps") or 500),
                buy_router_type=config.get_dex_router_type(str(opp.get("buy_dex") or ""), chain_id=chain_id_val, ignore_adapter=True),
                sell_router_type=config.get_dex_router_type(str(opp.get("sell_dex") or ""), chain_id=chain_id_val, ignore_adapter=True),
            )
        except Exception:
            q_res = {"ok": False}

        if not q_res.get("ok"):
            if float(opp.get("net_profit_usdt") or 0.0) > 0.0:
                opp["onchain_quoter_verified"] = False
                opp["is_profitable"] = False
                opp["profitability_status"] = "UNVERIFIED_QUOTER_FAIL"
            return

        amt_in_f = float(opp.get("amount_in") or trade_amount or 1.0)
        g_ret = float(q_res["gross_return_usdt"])
        g_prof = float(q_res["gross_profit_usdt"])
        gas_u = float(opp.get("gas_cost_usdt") or gas_cost_usdt or 0.0)
        n_prof = g_prof - gas_u
        n_pct = (n_prof / amt_in_f) * 100.0 if amt_in_f > 0 else 0.0
        sp_pct = float(q_res["spread_pct"])
        base_dec = int(q_res.get("base_decimals") or 18)
        weth_exact = float(q_res["leg1_raw"]) / float(10 ** base_dec)

        gas_safety_mult = float(getattr(config, "LIVE_GAS_SAFETY_MULT", 1.5))
        req_margin = float(config.compute_required_net_profit_usdt(amt_in_f, user_settings=user_settings, trading_mode=mode))
        meets_live_gate = bool(
            n_prof > 0.0
            and g_prof >= (gas_u * gas_safety_mult + req_margin)
            and not opp.get("is_illiquid")
            and not opp.get("unrealistic_spread_guard")
            and opp.get("is_gas_acceptable", True)
        )
        opp["weth_amount"] = round(weth_exact, 6)
        opp["leg1_output_raw"] = int(q_res["leg1_raw"])
        opp["leg2_output_raw"] = int(q_res["leg2_raw"])
        opp["gross_return_usdt"] = round(g_ret, 4)
        opp["gross_profit_usdt"] = round(g_prof, 4)
        opp["net_profit_usdt"] = round(n_prof, 4)
        opp["net_profit_percent"] = round(n_pct, 2)
        opp["roi_pct"] = round(n_pct, 2)
        opp["spread_pct"] = round(sp_pct, 4)
        opp["onchain_quoter_verified"] = True
        opp["is_estimate"] = False
        opp["is_profitable"] = meets_live_gate
        opp["profitability_status"] = (
            "PROFITABLE"
            if meets_live_gate
            else ("UNPROFITABLE_NEGATIVE_NET" if n_prof <= 0.0 else "BELOW_MIN_PROFIT")
        )

    opportunities.sort(key=opp_net_profit_rank_key, reverse=True)
    if mode == "LIVE" and opportunities:
        verified_top = False
        for cand in opportunities:
            if float(cand.get("net_profit_usdt") or 0.0) > 0.0 or not verified_top:
                _verify_live_v3_opp_onchain(cand)
                verified_top = True
        opportunities.sort(key=opp_net_profit_rank_key, reverse=True)
    best = select_best_opportunity(opportunities)
    return {
        "best_route": best,
        "opportunities": opportunities,
        "top_opportunities": opportunities[:10],
        "prices": prices,
        "dex_prices": dex_prices,
        "reserves": reserves,
        "trade_amount": trade_amount,
        "chain_id": best["chain_id"],
        "chain_name": best["chain_name"],
        "chain_label": best["chain_label"],
        "token_pair": active_symbol,
        "buy_dex": best["buy_dex"],
        "sell_dex": best["sell_dex"],
        "buy_price": best["buy_price"],
        "sell_price": best["sell_price"],
        "spread": best["spread_usdt"],
        "spread_pct": best["spread_pct"],
        "net_profit": best["net_profit_usdt"],
        "net_profit_percent": best["net_profit_percent"],
        "optimal_trade_amount": best.get("optimal_trade_amount", trade_amount),
        "recommended_amount_usdt": best.get("recommended_amount_usdt", trade_amount),
        "optimal_net_profit_usdt": best.get("optimal_net_profit_usdt", best["net_profit_usdt"]),
        "gas_cost_usdt": best["gas_cost_usdt"],
        "gas_price_gwei": best["gas_price_gwei"],
        "price_impact": best["max_price_impact_pct"],
        "weth_amount": best["weth_amount"],
        "eth_price_usdt": round(avg_eth_price, 2),
        "is_profitable": best["is_profitable"],
        "source": best.get("source", "simulated-pool"),
        "trading_mode": mode,
        "is_simulated": best.get("is_simulated", True),
        "gas_mode": best.get("gas_mode", "MOCK_SIMULATION"),
        "includes_l1_fee": best.get("includes_l1_fee", False),
        "timestamp": utc_now_ms(),
        "timestamp_utc": utc_now_iso(),
    }


def _best_tri_size(
    q1: Dict[str, Any],
    q2: Dict[str, Any],
    q3: Dict[str, Any],
    reverse_leg3: bool,
    max_trade_amount: float,
    tri_gas: float,
    fee_pct: float,
    reverse_leg2: bool = False,
) -> Tuple[float, float]:
    cap_amt = max(float(getattr(config, "MIN_TRADE_AMOUNT", 0.0001)), float(max_trade_amount or 20.0))
    best_amt = round(cap_amt, 4)
    best_net = None
    f1 = float(q1.get("fee_pct")) if q1.get("fee_pct") is not None else fee_pct
    f2 = float(q2.get("fee_pct")) if q2.get("fee_pct") is not None else fee_pct
    f3 = float(q3.get("fee_pct")) if q3.get("fee_pct") is not None else fee_pct
    for ratio in (0.10, 0.25, 0.50, 1.00):
        cand = round(min(cap_amt, max(0.0001, cap_amt * ratio)), 4)
        w = calculate_amount_out(cand, q1["quote_reserve"], q1["base_reserve"], fee_pct=f1)
        if w <= 0:
            continue
        mid = calculate_amount_out(
            w,
            q2["quote_reserve"] if reverse_leg2 else q2["base_reserve"],
            q2["base_reserve"] if reverse_leg2 else q2["quote_reserve"],
            fee_pct=f2,
        )
        if mid <= 0:
            continue
        fin = calculate_amount_out(
            mid,
            q3["quote_reserve"] if reverse_leg3 else q3["base_reserve"],
            q3["base_reserve"] if reverse_leg3 else q3["quote_reserve"],
            fee_pct=f3,
        )
        if fin <= 0:
            continue
        net_v = (fin - cand) - tri_gas
        if best_net is None or net_v > best_net:
            best_net = net_v
            best_amt = cand
    return best_amt, round(float(best_net if best_net is not None else -tri_gas), 4)


def compute_triangular_opportunities(
    quotes_by_pair: Dict[str, Dict[str, Dict[str, Any]]],
    trade_amount: float,
    chain_id: int,
    chain_name: str,
    chain_label: str,
    gas_cost_usdt: float,
    gas_price_gwei: float,
    eth_price_usdt: float,
    mode: str = "MOCK",
    max_trade_amount: Optional[float] = None,
    user_settings: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Compute implied 3-token triangular spreads across Arbitrum DEXs (including low-fee V3 multi-hop routes).

    Evaluates:
    - WETH <-> USDT <-> USDC (Cycle A: USDT -> WETH -> USDC -> USDT, Cycle B: USDC -> WETH -> USDT -> USDC)
    - USDC <-> WETH <-> {ARB, GMX, PENDLE} (USDC -> WETH -> TOK -> USDC and reverse)
    Every route starts and ends in USDC or USDT with zero wallet WETH balance required.
    """
    q_weth_usdt = quotes_by_pair.get("WETH/USDT") or {}
    q_weth_usdc = quotes_by_pair.get("WETH/USDC") or {}
    if (not q_weth_usdt and not q_weth_usdc) or trade_amount <= 0:
        return []

    fee_pct = float(getattr(config, "DEX_PROTOCOL_FEE_PCT", 0.30))
    tri_gas = round(max(0.0001, float(gas_cost_usdt) * 1.35), 4)
    results: List[Dict[str, Any]] = []
    cap_for_opt = max_trade_amount if max_trade_amount is not None else trade_amount

    def _valid(q: Dict[str, Any]) -> bool:
        return (
            float(q.get("spot_price", 0.0)) > 0
            and float(q.get("base_reserve", 0.0)) > 0
            and float(q.get("quote_reserve", 0.0)) > 0
        )

    def _append_tri(
        token_pair: str,
        underlying_pair: str,
        eth_path: str,
        path: str,
        d1: str,
        d2: str,
        d3: str,
        q1: Dict[str, Any],
        q2: Dict[str, Any],
        q3: Dict[str, Any],
        reverse_leg3: bool,
        final_out: float,
        spot_spread_pct: float,
        legs: List[Dict[str, Any]],
        reverse_leg2: bool = False,
    ) -> None:
        gross_p = final_out - trade_amount
        net_p = gross_p - tri_gas
        net_pct = (net_p / trade_amount) * 100.0
        opt_tri_amt, opt_tri_net = _best_tri_size(
            q1, q2, q3, reverse_leg3, cap_for_opt, tri_gas, fee_pct, reverse_leg2=reverse_leg2
        )
        is_sim = bool(mode == "MOCK" or any(q.get("source") != "on-chain-rpc" for q in (q1, q2, q3)))
        tri_exec_status = (
            "QUOTE_ONLY"
            if any(
                (q.get("execution_status") == "QUOTE_ONLY" and not (config.is_v3_dex(dx, chain_id=chain_id) and is_v3_execution_ready(dx, chain_id=chain_id, user_settings=user_settings)))
                or (config.is_v3_dex(dx, chain_id=chain_id) and not is_v3_execution_ready(dx, chain_id=chain_id, user_settings=user_settings))
                for dx, q in ((d1, q1), (d2, q2), (d3, q3))
            )
            else "EXECUTABLE"
        )
        max_spread_cap = get_max_realistic_spread_pct(mode=mode)
        is_unrealistic_tri = bool(
            is_spread_capped_pair(token_pair)
            and spot_spread_pct > max_spread_cap
        )
        funding_tok = path.split("->")[0].strip() if "->" in path else ("USDC" if "/USDC" in token_pair else "USDT")
        results.append({
            "route_type": "TRIANGULAR",
            "is_triangular": True,
            "execution_status": tri_exec_status,
            "funding_token": funding_tok,
            "requires_weth_balance": False,
            "token_pair": token_pair,
            "underlying_pair": underlying_pair,
            "eth_path": eth_path,
            "path": path,
            "buy_dex": d1,
            "mid_dex": d2,
            "sell_dex": d3,
            "optimal_trade_amount": opt_tri_amt,
            "recommended_amount_usdt": opt_tri_amt,
            "optimal_net_profit_usdt": opt_tri_net,
            "legs": legs,
            "chain_id": chain_id,
            "chain_name": chain_name,
            "chain_label": chain_label,
            "amount_in": trade_amount,
            "gross_return_usdt": round(final_out, 4),
            "gross_profit_usdt": round(gross_p, 4),
            "gas_cost_usdt": tri_gas,
            "gas_price_gwei": gas_price_gwei,
            "eth_price_usdt": round(eth_price_usdt, 2),
            "net_profit_usdt": round(net_p, 4),
            "net_profit_percent": round(net_pct, 2),
            "spread_usdt": round(gross_p, 4),
            "spread_pct": round(spot_spread_pct, 3),
            "unrealistic_spread_guard": is_unrealistic_tri,
            "profitability_status": "UNREALISTIC_SPREAD_GUARD" if is_unrealistic_tri else ("PROFITABLE" if (net_p > 0 and net_pct > 0) else "UNPROFITABLE_NEGATIVE_NET"),
            "is_profitable": bool((not is_unrealistic_tri) and net_p > 0 and net_pct > 0),
            "trading_mode": mode,
            "is_simulated": is_sim,
        })

    for stable_sym in ("USDC",):
        pair_weth_stable = f"WETH/{stable_sym}"
        pair_stable_usdt = f"{stable_sym}/USDT"
        q_weth_stable = quotes_by_pair.get(pair_weth_stable) or {}
        q_stable_usdt = quotes_by_pair.get(pair_stable_usdt) or {}
        if not q_weth_stable or not q_stable_usdt:
            continue

        # Cycle A: USDT -> WETH (d1: WETH/USDT) -> <stable_sym> (d2: WETH/<stable_sym>) -> USDT (d3: <stable_sym>/USDT)
        for d1, q1 in q_weth_usdt.items():
            if not _valid(q1):
                continue
            f1 = float(q1.get("fee_pct")) if q1.get("fee_pct") is not None else fee_pct
            weth_out = calculate_amount_out(trade_amount, q1["quote_reserve"], q1["base_reserve"], fee_pct=f1)
            if weth_out <= 0:
                continue
            for d2, q2 in q_weth_stable.items():
                if not _valid(q2):
                    continue
                f2 = float(q2.get("fee_pct")) if q2.get("fee_pct") is not None else fee_pct
                stable_out = calculate_amount_out(weth_out, q2["base_reserve"], q2["quote_reserve"], fee_pct=f2)
                if stable_out <= 0:
                    continue
                for d3, q3 in q_stable_usdt.items():
                    if not _valid(q3):
                        continue
                    f3 = float(q3.get("fee_pct")) if q3.get("fee_pct") is not None else fee_pct
                    usdt_out = calculate_amount_out(stable_out, q3["base_reserve"], q3["quote_reserve"], fee_pct=f3)
                    if usdt_out <= 0:
                        continue
                    spot_spread_pct = ((q2["spot_price"] * q3["spot_price"] / q1["spot_price"]) - 1.0) * 100.0
                    _append_tri(
                        f"WETH/USDT/{stable_sym}", "WETH/USDT",
                        f"WETH -> USDT -> {stable_sym} -> WETH",
                        f"USDT -> WETH -> {stable_sym} -> USDT",
                        d1, d2, d3, q1, q2, q3, False, usdt_out, spot_spread_pct,
                        [
                            {"pair": "WETH/USDT", "dex": d1, "action": "BUY WETH", "spot_price": q1["spot_price"]},
                            {"pair": pair_weth_stable, "dex": d2, "action": "SELL WETH", "spot_price": q2["spot_price"]},
                            {"pair": pair_stable_usdt, "dex": d3, "action": f"{stable_sym}->USDT", "spot_price": q3["spot_price"]},
                        ],
                    )

        # Cycle B: <stable_sym> -> WETH (d1: WETH/<stable_sym>) -> USDT (d2: WETH/USDT) -> <stable_sym> (d3: <stable_sym>/USDT reversed)
        for d1, q1 in q_weth_stable.items():
            if not _valid(q1):
                continue
            f1 = float(q1.get("fee_pct")) if q1.get("fee_pct") is not None else fee_pct
            weth_out = calculate_amount_out(trade_amount, q1["quote_reserve"], q1["base_reserve"], fee_pct=f1)
            if weth_out <= 0:
                continue
            for d2, q2 in q_weth_usdt.items():
                if not _valid(q2):
                    continue
                f2 = float(q2.get("fee_pct")) if q2.get("fee_pct") is not None else fee_pct
                usdt_out = calculate_amount_out(weth_out, q2["base_reserve"], q2["quote_reserve"], fee_pct=f2)
                if usdt_out <= 0:
                    continue
                for d3, q3 in q_stable_usdt.items():
                    if not _valid(q3):
                        continue
                    f3 = float(q3.get("fee_pct")) if q3.get("fee_pct") is not None else fee_pct
                    stable_out = calculate_amount_out(usdt_out, q3["quote_reserve"], q3["base_reserve"], fee_pct=f3)
                    if stable_out <= 0:
                        continue
                    spot_spread_pct = ((q2["spot_price"] / q3["spot_price"] / q1["spot_price"]) - 1.0) * 100.0
                    _append_tri(
                        f"WETH/{stable_sym}/USDT", pair_weth_stable,
                        f"WETH -> {stable_sym} -> USDT -> WETH",
                        f"{stable_sym} -> WETH -> USDT -> {stable_sym}",
                        d1, d2, d3, q1, q2, q3, True, stable_out, spot_spread_pct,
                        [
                            {"pair": pair_weth_stable, "dex": d1, "action": "BUY WETH", "spot_price": q1["spot_price"]},
                            {"pair": "WETH/USDT", "dex": d2, "action": "SELL WETH", "spot_price": q2["spot_price"]},
                            {"pair": pair_stable_usdt, "dex": d3, "action": f"USDT->{stable_sym}", "spot_price": q3["spot_price"]},
                        ],
                    )

    for bridge_tok in ("ARB", "GMX", "PENDLE"):
        if not q_weth_usdc:
            break
        pair_tok_usdc = f"{bridge_tok}/USDC"
        pair_tok_weth = f"{bridge_tok}/WETH"
        q_tok_usdc = quotes_by_pair.get(pair_tok_usdc) or {}
        q_tok_weth = quotes_by_pair.get(pair_tok_weth) or {}
        if not q_tok_usdc or not q_tok_weth:
            continue

        # Low-fee V3 pools prioritized (<= 500 bps / V3) while retaining best valid quotes
        def _tri_pool_items(q_map: Dict[str, Dict[str, Any]]) -> List[Tuple[str, Dict[str, Any]]]:
            items = [(dx, qv) for dx, qv in q_map.items() if _valid(qv)]
            items.sort(
                key=lambda item: (
                    1 if (item[1].get("is_v3") or config.is_v3_dex(item[0], chain_id=chain_id)) else 0,
                    -float(item[1].get("fee_pct") if item[1].get("fee_pct") is not None else fee_pct),
                ),
                reverse=True,
            )
            return items[:4]

        l_weth_usdc = _tri_pool_items(q_weth_usdc)
        l_tok_weth = _tri_pool_items(q_tok_weth)
        l_tok_usdc = _tri_pool_items(q_tok_usdc)

        # V3 Cycle 1: USDC -> WETH (d1: WETH/USDC) -> TOK (d2: TOK/WETH) -> USDC (d3: TOK/USDC)
        for d1, q1 in l_weth_usdc:
            f1 = float(q1.get("fee_pct")) if q1.get("fee_pct") is not None else fee_pct
            weth_out = calculate_amount_out(trade_amount, q1["quote_reserve"], q1["base_reserve"], fee_pct=f1)
            if weth_out <= 0:
                continue
            for d2, q2 in l_tok_weth:
                f2 = float(q2.get("fee_pct")) if q2.get("fee_pct") is not None else fee_pct
                tok_out = calculate_amount_out(weth_out, q2["quote_reserve"], q2["base_reserve"], fee_pct=f2)
                if tok_out <= 0:
                    continue
                for d3, q3 in l_tok_usdc:
                    f3 = float(q3.get("fee_pct")) if q3.get("fee_pct") is not None else fee_pct
                    usdc_out = calculate_amount_out(tok_out, q3["base_reserve"], q3["quote_reserve"], fee_pct=f3)
                    if usdc_out <= 0:
                        continue
                    spot_spread_pct = ((q3["spot_price"] / max(q1["spot_price"] * q2["spot_price"], 1e-12)) - 1.0) * 100.0
                    _append_tri(
                        f"USDC/WETH/{bridge_tok}", pair_tok_usdc,
                        f"USDC -> WETH -> {bridge_tok} -> USDC",
                        f"USDC -> WETH -> {bridge_tok} -> USDC",
                        d1, d2, d3, q1, q2, q3, False, usdc_out, spot_spread_pct,
                        [
                            {"pair": "WETH/USDC", "dex": d1, "action": "USDC->WETH", "spot_price": q1["spot_price"], "fee_pct": f1},
                            {"pair": pair_tok_weth, "dex": d2, "action": f"WETH->{bridge_tok}", "spot_price": q2["spot_price"], "fee_pct": f2},
                            {"pair": pair_tok_usdc, "dex": d3, "action": f"{bridge_tok}->USDC", "spot_price": q3["spot_price"], "fee_pct": f3},
                        ],
                        reverse_leg2=True,
                    )

        # V3 Cycle 2: USDC -> TOK (d1: TOK/USDC) -> WETH (d2: TOK/WETH) -> USDC (d3: WETH/USDC)
        for d1, q1 in l_tok_usdc:
            f1 = float(q1.get("fee_pct")) if q1.get("fee_pct") is not None else fee_pct
            tok_out = calculate_amount_out(trade_amount, q1["quote_reserve"], q1["base_reserve"], fee_pct=f1)
            if tok_out <= 0:
                continue
            for d2, q2 in l_tok_weth:
                f2 = float(q2.get("fee_pct")) if q2.get("fee_pct") is not None else fee_pct
                weth_out = calculate_amount_out(tok_out, q2["base_reserve"], q2["quote_reserve"], fee_pct=f2)
                if weth_out <= 0:
                    continue
                for d3, q3 in l_weth_usdc:
                    f3 = float(q3.get("fee_pct")) if q3.get("fee_pct") is not None else fee_pct
                    usdc_out = calculate_amount_out(weth_out, q3["base_reserve"], q3["quote_reserve"], fee_pct=f3)
                    if usdc_out <= 0:
                        continue
                    spot_spread_pct = (((q2["spot_price"] * q3["spot_price"]) / max(q1["spot_price"], 1e-12)) - 1.0) * 100.0
                    _append_tri(
                        f"USDC/{bridge_tok}/WETH", pair_tok_usdc,
                        f"USDC -> {bridge_tok} -> WETH -> USDC",
                        f"USDC -> {bridge_tok} -> WETH -> USDC",
                        d1, d2, d3, q1, q2, q3, False, usdc_out, spot_spread_pct,
                        [
                            {"pair": pair_tok_usdc, "dex": d1, "action": f"USDC->{bridge_tok}", "spot_price": q1["spot_price"], "fee_pct": f1},
                            {"pair": pair_tok_weth, "dex": d2, "action": f"{bridge_tok}->WETH", "spot_price": q2["spot_price"], "fee_pct": f2},
                            {"pair": "WETH/USDC", "dex": d3, "action": "WETH->USDC", "spot_price": q3["spot_price"], "fee_pct": f3},
                        ],
                        reverse_leg2=False,
                    )

    results.sort(
        key=lambda x: (not bool(x.get("unrealistic_spread_guard")), bool(x.get("is_profitable")), x["net_profit_usdt"], x.get("spread_pct", 0.0)),
        reverse=True,
    )
    return results


def scan_arbitrage_opportunities(
    custom_amount: Optional[float] = None,
    chain_id: Optional[int] = None,
    *,
    user_id: Optional[int] = None,
    pairs: Optional[Any] = None,
    trading_mode: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Scan all configured pairs and V2 DEX combinations on the target chain and rank by net profit."""
    return analyze_market(
        custom_amount=custom_amount,
        chain_id=chain_id,
        user_id=user_id,
        trading_mode=trading_mode,
        scan_all_pairs=True,
        pairs=pairs,
    )


def analyze_market(
    custom_amount: Optional[float] = None,
    chain_id: Optional[int] = None,
    *,
    user_id: Optional[int] = None,
    symbol: Optional[str] = None,
    trading_mode: Optional[str] = None,
    scan_all_pairs: Optional[bool] = None,
    pairs: Optional[Any] = None,
    pre_fetched_quotes: Optional[Dict[str, Dict[str, Any]]] = None,
    skip_alt_pair_enrich: bool = False,
) -> Optional[Dict[str, Any]]:
    """Scan all supported DEX pools for executable arbitrage routes.
    
    On Arbitrum One (42161) when scanning default market or scan_all_pairs=True, scans all
    configured pairs (WETH/USDC, WETH/USDT, USDC/USDT) across all V2 DEXs and selects the
    highest net-profit route after gas and slippage.
    """
    scan_start_perf = time.perf_counter()
    user_settings = {}
    if isinstance(user_id, int) and user_id > 0:
        try:
            user_settings = load_all_bot_settings(user_id=user_id) or {}
        except Exception:
            user_settings = {}

    global_mode = str(getattr(config, "TRADING_MODE", "MOCK")).upper()
    req_mode = str(trading_mode or user_settings.get("trading_mode") or global_mode).upper()
    mode = req_mode if req_mode in ("MOCK", "TESTNET", "LIVE") else global_mode

    min_trade = float(getattr(config, "MIN_TRADE_AMOUNT", 0.0001))
    max_trade = _resolve_user_max_trade_amount(user_settings)

    if custom_amount is not None:
        try:
            trade_amount = float(custom_amount)
        except (ValueError, TypeError):
            trade_amount = float(user_settings.get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0)))
    else:
        trade_amount = float(user_settings.get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0)))
        if mode in ("LIVE", "TESTNET") and isinstance(user_id, int) and user_id > 0:
            try:
                from wallet_manager import get_wallet_balances
                wb = get_wallet_balances(
                    wallet_address=user_settings.get("wallet_address") or None,
                    chain_id=chain_id or user_settings.get("chain_id"),
                    user_id=user_id,
                )
                if wb.get("is_connected") and float(wb.get("total_stable_usdt", 0.0)) > 0.0:
                    trade_amount = calculate_dynamic_trade_amount(
                        float(wb.get("total_stable_usdt", 0.0)),
                        requested_amount=trade_amount,
                        max_trade_amount=max_trade,
                    )
            except Exception:
                pass

    trade_amount = max(trade_amount, min_trade)
    trade_amount = min(trade_amount, max_trade)

    if chain_id is not None:
        chain_id_val = int(chain_id)
    elif user_settings.get("chain_id") is not None:
        chain_id_val = int(user_settings["chain_id"])
    else:
        chain_id_val = int(getattr(config, "CHAIN_ID", 42161))

    chain_entry = config.CHAIN_REGISTRY.get(chain_id_val, {})
    chain_name_val = chain_entry.get("name", getattr(config, "DEFAULT_CHAIN", "arbitrum"))
    chain_label_val = chain_entry.get("label", "Arbitrum One")
    if symbol and "/" in str(symbol):
        active_symbol = str(symbol).strip()
    elif user_settings.get("symbol") and "/" in str(user_settings.get("symbol")):
        active_symbol = str(user_settings["symbol"]).strip()
    elif chain_id is not None:
        active_symbol = chain_entry.get("default_symbol", config.SYMBOL)
    else:
        active_symbol = config.SYMBOL

    is_routers_valid, router_reason, _ = config.validate_chain_dex_routers(chain_id_val)
    if not is_routers_valid:
        return {
            "success": False,
            "arbitrage_available": False,
            "status": "ARBITRAGE_UNAVAILABLE",
            "message": router_reason,
            "skip_reason": router_reason,
            "chain_id": chain_id_val,
            "chain_name": chain_name_val,
            "chain_label": chain_label_val,
            "routes": [],
            "best_route": None,
            "is_profitable": False,
            "net_profit_usdt": 0.0,
            "prices": {},
            "source": "unknown",
            "trading_mode": mode,
            "is_simulated": True,
            "gas_mode": "MOCK_SIMULATION" if mode == "MOCK" else "LIVE_ONCHAIN",
            "includes_l1_fee": bool(mode != "MOCK"),
            "timestamp": utc_now_ms(),
            "timestamp_utc": utc_now_iso(),
        }

    use_multi_pair = bool(scan_all_pairs) if scan_all_pairs is not None else (chain_id_val == 42161 and symbol is None)
    v3_ready_flag = 1 if is_v3_execution_ready("Uniswap_V3", chain_id=chain_id_val, user_settings=user_settings) else 0
    v3_only_flag = 1 if config.get_low_fee_v3_only(user_settings) else 0
    min_liq_flag = round(config.get_min_pool_liquidity_usd(user_settings), 2)
    if use_multi_pair:
        target_pairs = list(pairs or chain_entry.get("supported_pairs") or chain_info_pairs_fallback(chain_entry)) if False else list(pairs or chain_entry.get("supported_pairs") or chain_entry.get("pairs") or ["WETH/USDC", "WETH/USDT", "USDC/USDT"])
        tri_bridge_pairs = (
            [p for p in getattr(config, "TRIANGULAR_BRIDGE_PAIRS_42161", ("ARB/WETH", "GMX/WETH", "PENDLE/WETH")) if p not in target_pairs]
            if chain_id_val == 42161
            else []
        )
        now = time.time()
        cache_key = f"{chain_id_val}_{mode}_{v3_ready_flag}_{v3_only_flag}_{min_liq_flag}_{round(trade_amount, 4)}_MULTI_{','.join(target_pairs)}"
        if cache_key in _MARKET_CACHE:
            c_time, c_market = _MARKET_CACHE[cache_key]
            if now - c_time < _MARKET_CACHE_TTL:
                return c_market

        mc_quotes_by_pair = None
        mc3_ms: Optional[float] = None
        quote_scan_start_perf = time.perf_counter()
        if "Mock" not in type(get_all_dex_quotes).__name__:
            try:
                mc3_start_perf = time.perf_counter()
                mc_quotes_by_pair = fetch_all_quotes_multicall3(
                    trade_amount,
                    chain_id=chain_id_val,
                    trading_mode=mode,
                    pairs=target_pairs + tri_bridge_pairs,
                )
                mc3_ms = round((time.perf_counter() - mc3_start_perf) * 1000.0, 2)
            except Exception:
                mc_quotes_by_pair = None

        from concurrent.futures import ThreadPoolExecutor
        def _scan_pair(pair_item: str):
            ps = pair_item.split("/")
            b_sym = ps[0] if len(ps) > 0 else "WETH"
            q_sym = ps[1] if len(ps) > 1 else "USDT"
            prefetched = mc_quotes_by_pair.get(pair_item) if isinstance(mc_quotes_by_pair, dict) else None
            return _evaluate_single_pair(
                b_sym, q_sym, pair_item, trade_amount, chain_id_val, chain_name_val, chain_label_val,
                mode, global_mode, router_reason=router_reason, is_routers_valid=is_routers_valid,
                max_trade_amount=max_trade, pre_fetched_quotes=prefetched, user_settings=user_settings,
            )

        with ThreadPoolExecutor(max_workers=min(len(target_pairs), 2)) as ex:
            pair_results = list(ex.map(_scan_pair, target_pairs))
        quote_scan_ms = round((time.perf_counter() - quote_scan_start_perf) * 1000.0, 2)

        quotes_by_pair: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for pair_item, r in zip(target_pairs, pair_results):
            if isinstance(r, dict):
                pair_k = r.get("token_pair") or pair_item
                quotes_by_pair[pair_k] = r.get("dex_prices") or {}
        if chain_id_val == 42161 and tri_bridge_pairs:
            v3_proto_names = list((chain_entry.get("v3_protocols") or {}).keys())
            for bp in tri_bridge_pairs:
                if bp in quotes_by_pair and quotes_by_pair[bp]:
                    continue
                if isinstance(mc_quotes_by_pair, dict) and mc_quotes_by_pair.get(bp):
                    quotes_by_pair[bp] = mc_quotes_by_pair[bp]
                elif mode == "MOCK" and "Mock" not in type(get_all_dex_quotes).__name__ and v3_proto_names:
                    b_s, q_s = bp.split("/", 1)
                    tri_v3_map = {}
                    for v3n in v3_proto_names:
                        try:
                            q_tri = fetch_v3_quote(v3n, trade_amount, b_s, q_s, chain_id=chain_id_val, trading_mode=mode)
                            if q_tri is not None:
                                tri_v3_map[v3n] = q_tri
                        except Exception:
                            pass
                    if tri_v3_map:
                        quotes_by_pair[bp] = tri_v3_map

        valid_results = [r for r in pair_results if r and r.get("best_route")]
        if not valid_results:
            none_results = [r for r in pair_results if r is not None]
            if none_results:
                fallback_res = dict(none_results[0])
                fallback_res["dex_prices"] = enrich_dex_prices_for_chain(
                    chain_id=chain_id_val,
                    active_symbol=fallback_res.get("token_pair") or active_symbol,
                    prices=fallback_res.get("prices") or {},
                    reserves=fallback_res.get("reserves") or {},
                    quotes_by_pair=quotes_by_pair,
                    alt_fetch_amount=trade_amount,
                    trading_mode=mode,
                )
                return fallback_res
            return None

        all_opps = []
        eth_prices_seen = []
        enforce_multi_v3 = bool(v3_only_flag and len(chain_entry.get("v3_protocols") or {}) >= 2)
        for r in valid_results:
            for o in (r.get("opportunities") or []):
                if o.get("no_v3_route"):
                    continue
                if enforce_multi_v3 and (
                    config.is_v2_dex_name(o.get("buy_dex"), o, chain_id=chain_id_val)
                    or config.is_v2_dex_name(o.get("sell_dex"), o, chain_id=chain_id_val)
                ):
                    continue
                all_opps.append(o)
            ep = float(r.get("eth_price_usdt") or 0.0)
            if ep > 10.0 and ("ETH" in str(r.get("token_pair", "")).upper()):
                eth_prices_seen.append(ep)

        if not all_opps:
            all_opps = [r["best_route"] for r in valid_results if r.get("best_route")]

        # Attach execution_status dynamically if quotes missed it (e.g., unit mocks injecting V3 names)
        for opp_item in all_opps:
            if "execution_status" not in opp_item:
                bd = str(opp_item.get("buy_dex") or "")
                sd = str(opp_item.get("sell_dex") or "")
                is_qo = (
                    (config.is_v3_dex(bd, chain_id=chain_id_val) and not is_v3_execution_ready(bd, chain_id=chain_id_val, user_settings=user_settings))
                    or (config.is_v3_dex(sd, chain_id=chain_id_val) and not is_v3_execution_ready(sd, chain_id=chain_id_val, user_settings=user_settings))
                )
                opp_item["execution_status"] = "QUOTE_ONLY" if is_qo else "EXECUTABLE"

        all_opps.sort(key=opp_net_profit_rank_key, reverse=True)
        best = select_best_opportunity(all_opps)
        winning_pair = best.get("token_pair", active_symbol)
        winning_res = next((r for r in valid_results if r.get("token_pair") == winning_pair), valid_results[0])
        resolved_eth = round(sum(eth_prices_seen) / len(eth_prices_seen), 2) if eth_prices_seen else winning_res.get("eth_price_usdt", 3000.0)

        tri_opps = compute_triangular_opportunities(
            quotes_by_pair=quotes_by_pair,
            trade_amount=trade_amount,
            chain_id=chain_id_val,
            chain_name=chain_name_val,
            chain_label=chain_label_val,
            gas_cost_usdt=float(winning_res.get("gas_cost_usdt", 0.005)),
            gas_price_gwei=float(winning_res.get("gas_price_gwei", 0.02)),
            eth_price_usdt=resolved_eth,
            mode=mode,
            max_trade_amount=max_trade,
            user_settings=user_settings,
        )
        combined_top = sorted(
            all_opps[:10] + tri_opps[:10],
            key=opp_net_profit_rank_key,
            reverse=True,
        )[:10]

        enriched_dex_prices = enrich_dex_prices_for_chain(
            chain_id=chain_id_val,
            active_symbol=winning_pair,
            prices=winning_res.get("prices") or {},
            reserves=winning_res.get("reserves") or {},
            quotes_by_pair=quotes_by_pair,
            alt_fetch_amount=trade_amount,
            trading_mode=mode,
        )

        mc3_used_flag = bool(isinstance(mc_quotes_by_pair, dict) and any(mc_quotes_by_pair.values()))
        measured_scan_ms = mc3_ms if (mc3_used_flag and mc3_ms is not None) else quote_scan_ms
        market_data = {
            **winning_res,
            "dex_prices": enriched_dex_prices,
            "best_route": best,
            "opportunities": all_opps,
            "top_opportunities": combined_top,
            "triangular_opportunities": tri_opps[:10],
            "scanned_pairs": target_pairs,
            "scan_ms": measured_scan_ms,
            "mc3_ms": mc3_ms if mc3_ms is not None else measured_scan_ms,
            "full_scan_ms": round((time.perf_counter() - scan_start_perf) * 1000.0, 2),
            "multicall3_used": mc3_used_flag,
            "token_pair": winning_pair,
            "buy_dex": best["buy_dex"],
            "sell_dex": best["sell_dex"],
            "buy_price": best["buy_price"],
            "sell_price": best["sell_price"],
            "spread": best["spread_usdt"],
            "spread_pct": best["spread_pct"],
            "net_profit": best["net_profit_usdt"],
            "net_profit_percent": best["net_profit_percent"],
            "optimal_trade_amount": best.get("optimal_trade_amount", trade_amount),
            "recommended_amount_usdt": best.get("recommended_amount_usdt", trade_amount),
            "optimal_net_profit_usdt": best.get("optimal_net_profit_usdt", best["net_profit_usdt"]),
            "gas_cost_usdt": best["gas_cost_usdt"],
            "gas_price_gwei": best["gas_price_gwei"],
            "price_impact": best["max_price_impact_pct"],
            "weth_amount": best["weth_amount"],
            "eth_price_usdt": resolved_eth,
            "is_profitable": best["is_profitable"],
            "source": best.get("source", "simulated-pool"),
            "timestamp": utc_now_ms(),
            "timestamp_utc": utc_now_iso(),
        }
        _MARKET_CACHE[cache_key] = (now, market_data)
        return market_data

    parts = active_symbol.split("/")
    base_sym = parts[0] if len(parts) > 0 else "WETH"
    quote_sym = parts[1] if len(parts) > 1 else "USDT"
    now = time.time()
    cache_key = f"{chain_id_val}_{mode}_{v3_ready_flag}_{v3_only_flag}_{min_liq_flag}_{round(trade_amount, 4)}_{base_sym}_{quote_sym}"
    if cache_key in _MARKET_CACHE:
        c_time, c_market = _MARKET_CACHE[cache_key]
        if now - c_time < _MARKET_CACHE_TTL:
            return c_market

    single_scan_start_perf = time.perf_counter()
    market_data = _evaluate_single_pair(
        base_sym, quote_sym, active_symbol, trade_amount, chain_id_val, chain_name_val, chain_label_val,
        mode, global_mode, router_reason=router_reason, is_routers_valid=is_routers_valid,
        max_trade_amount=max_trade, pre_fetched_quotes=pre_fetched_quotes, user_settings=user_settings,
    )
    if market_data:
        market_data["scan_ms"] = round((time.perf_counter() - single_scan_start_perf) * 1000.0, 2)
    if market_data and market_data.get("best_route"):
        if not skip_alt_pair_enrich:
            market_data["dex_prices"] = enrich_dex_prices_for_chain(
                chain_id=chain_id_val,
                active_symbol=active_symbol,
                prices=market_data.get("prices") or {},
                reserves=market_data.get("reserves") or {},
                quotes_by_pair={active_symbol: market_data.get("dex_prices") or {}},
                alt_fetch_amount=trade_amount,
                trading_mode=mode,
            )
        _MARKET_CACHE[cache_key] = (now, market_data)
    return market_data


# ============================================================
# ATOMIC TRADE EXECUTION
# ============================================================

def _calculate_net_profit(
    trade_amt: float,
    buy_q: dict,
    sell_q: dict,
    gas_price_gwei: float,
    eth_price_usdt: float,
    chain_id: Optional[int] = None,
    trading_mode: Optional[str] = None,
    max_gas_price_gwei: Optional[float] = None,
    gas_cost_override_usd: Optional[float] = None,
    slippage_pct: Optional[float] = None,
    user_settings: Optional[Dict[str, Any]] = None,
    min_net_profit_pct: Optional[float] = None,
    quote_sym: Optional[str] = None,
    symbol: Optional[str] = None,
) -> dict:
    """Calculate complete net profit for a proposed arbitrage trade.

    Accounts for:
    - Both DEX swap fees (0.3% each leg = 0.6% total)
    - Real constant-product price impact on both legs
    - Actual on-chain gas cost in USD
    - Slippage worst-case reserve

    Returns a dict with all cost components + is_profitable flag.
    """
    default_fee_pct = float(getattr(config, "DEX_PROTOCOL_FEE_PCT", 0.30))
    buy_fee_pct = float(buy_q.get("fee_pct")) if buy_q.get("fee_pct") is not None else default_fee_pct
    sell_fee_pct = float(sell_q.get("fee_pct")) if sell_q.get("fee_pct") is not None else default_fee_pct
    fee_fraction_buy = get_dex_fee_fraction(buy_fee_pct)
    fee_fraction_sell = get_dex_fee_fraction(sell_fee_pct)
    avg_fee_pct = (buy_fee_pct + sell_fee_pct) / 2.0
    fee_fraction = (fee_fraction_buy + fee_fraction_sell) / 2.0

    # Leg 1: USDT → WETH on buy DEX (with exact V2/V3 pool fee applied)
    weth_out = calculate_amount_out(
        amount_in=trade_amt,
        reserve_in=buy_q["quote_reserve"],
        reserve_out=buy_q["base_reserve"],
        fee_pct=buy_fee_pct,
    )
    if weth_out <= 0:
        return {"is_profitable": False, "net_profit_usdt": -999.0, "skip_reason": "Zero WETH output on buy leg"}

    # Leg 2: WETH → USDT on sell DEX (with exact V2/V3 pool fee)
    usdt_out = calculate_amount_out(
        amount_in=weth_out,
        reserve_in=sell_q["base_reserve"],
        reserve_out=sell_q["quote_reserve"],
        fee_pct=sell_fee_pct,
    )
    if usdt_out <= 0:
        return {"is_profitable": False, "net_profit_usdt": -999.0, "skip_reason": "Zero USDT output on sell leg"}

    # Total DEX protocol fees paid across Leg 1 and Leg 2
    fee_leg1_usdt = trade_amt * fee_fraction_buy
    fee_leg2_usdt = (weth_out * sell_q.get("spot_price", 1.0)) * fee_fraction_sell
    total_dex_fees_usdt = fee_leg1_usdt + fee_leg2_usdt

    # Price impact on both legs
    buy_impact = calculate_price_impact(trade_amt, weth_out, 1.0 / buy_q["spot_price"] if buy_q["spot_price"] > 0 else 0)
    sell_impact = calculate_price_impact(weth_out, usdt_out, sell_q["spot_price"])
    max_impact = max(buy_impact, sell_impact)

    # Slippage protection boundary (amountOutMin):
    # min_usdt_out is an execution-protection boundary enforced on-chain, not a realized cash expense.
    eff_slippage_pct = float(slippage_pct if slippage_pct is not None else getattr(config, "SLIPPAGE_PCT", 0.5))
    min_usdt_out = calculate_slippage_min_out(usdt_out, eff_slippage_pct)
    slippage_cost_usdt = 0.0
    slippage_buffer_usdt = round(max(0.0, usdt_out - min_usdt_out), 6)

    # Real on-chain gas cost in USD aligned 1:1 with estimate_arbitrage_gas_cost_usd / _evaluate_single_pair
    eth_price_f = float(eth_price_usdt) if eth_price_usdt is not None else 0.0
    if eth_price_f <= 0:
        return {"is_profitable": False, "net_profit_usdt": -999.0, "skip_reason": "MISSING_PRICE_DATA: ETH spot price unavailable for gas conversion"}

    buy_cid = chain_id if chain_id is not None else (buy_q.get("chain_id") or getattr(config, "CHAIN_ID", 42161))
    eff_mode = str(trading_mode or getattr(config, "TRADING_MODE", "MOCK")).upper()
    if gas_cost_override_usd is not None and float(gas_cost_override_usd) > 0:
        raw_l2_gas_usd = float(gas_cost_override_usd)
    else:
        GAS_UNITS_ESTIMATE = int(getattr(config, "ESTIMATED_GAS_UNITS", 250_000))
        gas_cost_eth = (GAS_UNITS_ESTIMATE * gas_price_gwei * 1e-9)
        raw_l2_gas_usd = gas_cost_eth * eth_price_f
    gas_cost_usdt = round(_effective_gas_cost_usd(raw_l2_gas_usd, trade_amt, chain_id=buy_cid, trading_mode=eff_mode), 4)

    # Gross profit = expected raw output − input
    # (DEX swap fees and pool price impact are already embedded in usdt_out via constant-product formula)
    gross_profit_usdt = usdt_out - trade_amt

    # Net profit = Gross profit - realistic gas cost
    # (DEX fees and price impact are already embedded in usdt_out;
    # slippage tolerance defines amountOutMin for on-chain execution protection, NOT an upfront realized cash expense)
    net_profit_usdt = gross_profit_usdt - gas_cost_usdt
    net_profit_pct = (net_profit_usdt / trade_amt) * 100.0 if trade_amt > 0 else 0.0

    effective_gas_ceiling = (
        float(max_gas_price_gwei)
        if max_gas_price_gwei is not None and float(max_gas_price_gwei) > 0
        else config.get_max_gas_price_gwei()
    )
    is_gas_ok = (gas_price_gwei <= effective_gas_ceiling) and (gas_cost_usdt > 0)
    is_impact_ok = max_impact <= float(getattr(config, "MAX_PRICE_IMPACT_PCT", 1.0))
    min_profit_threshold = compute_required_net_profit_usdt(
        trade_amt,
        user_settings=user_settings,
        trading_mode=eff_mode,
        min_profit_pct=min_net_profit_pct,
    )

    is_profitable = (
        net_profit_usdt > 0.0
        and net_profit_usdt >= min_profit_threshold
        and net_profit_pct > 0.0
        and is_gas_ok
        and is_impact_ok
    )

    return {
        "is_profitable": is_profitable,
        "weth_out": round(weth_out, 8),
        "usdt_out": round(usdt_out, 6),
        "gross_profit_usdt": round(gross_profit_usdt, 6),
        "dex_fees_usdt": round(total_dex_fees_usdt, 6),
        "dex_fee_pct": round(fee_fraction * 100.0, 2),
        "dex_fee_fraction": fee_fraction,
        "dex_fee_leg1_usdt": round(fee_leg1_usdt, 6),
        "dex_fee_leg2_usdt": round(fee_leg2_usdt, 6),
        "gas_cost_usdt": round(gas_cost_usdt, 6),
        "slippage_cost_usdt": round(slippage_cost_usdt, 6),
        "slippage_buffer_usdt": round(slippage_buffer_usdt, 6),
        "slippage_pct": round(eff_slippage_pct, 4),
        "required_net_profit_usdt": round(min_profit_threshold, 6),
        "net_profit_usdt": round(net_profit_usdt, 6),
        "net_profit_pct": round(net_profit_pct, 4),
        "buy_impact_pct": round(buy_impact, 4),
        "sell_impact_pct": round(sell_impact, 4),
        "max_price_impact_pct": round(max_impact, 4),
        "gas_price_gwei": gas_price_gwei,
        "min_usdt_out": round(min_usdt_out, 6),
        "is_gas_acceptable": is_gas_ok,
        "is_impact_acceptable": is_impact_ok,
        "skip_reason": "" if is_profitable else (
            (lambda q_lbl: (
                f"INSUFFICIENT_PROFIT: Net ${net_profit_usdt:.6f} {q_lbl} is below threshold (${min_profit_threshold:.6f} {q_lbl}) "
                f"(Gross ${gross_profit_usdt:.6f} - Gas ${gas_cost_usdt:.6f})"
            ))(
                str(quote_sym).strip().upper()
                if quote_sym
                else (str(symbol).split("/")[1].strip().upper() if symbol and "/" in str(symbol) else "USD")
            )
            if is_gas_ok and is_impact_ok
            else (f"Gas too high ({gas_price_gwei:.2f} Gwei)" if not is_gas_ok
                  else f"Price impact too high ({max_impact:.2f}%)")
        ),
    }


def resolve_funded_stablecoin_balance(
    wb: Optional[Dict[str, Any]],
    preferred_quote_sym: str = "USDC",
) -> Tuple[str, float, float, float]:
    """Inspect both native USDC and USDT balances and return (funded_sym, funded_bal, usdc_bal, usdt_bal)."""
    data = wb if isinstance(wb, dict) else {}
    usdc_bal = float(data.get("native_usdc") if data.get("native_usdc") is not None else data.get("usdc", 0.0) or 0.0)
    usdt_bal = float(data.get("usdt", 0.0) or 0.0)
    pref = str(preferred_quote_sym or "USDC").strip().upper()
    if pref == "USDC" and usdc_bal > 0.0:
        return ("USDC", usdc_bal, usdc_bal, usdt_bal)
    if pref == "USDT" and usdt_bal > 0.0:
        return ("USDT", usdt_bal, usdc_bal, usdt_bal)
    if usdc_bal >= usdt_bal and usdc_bal > 0.0:
        return ("USDC", usdc_bal, usdc_bal, usdt_bal)
    if usdt_bal > 0.0:
        return ("USDT", usdt_bal, usdc_bal, usdt_bal)
    fallback_total = float(data.get("total_stable_usdt", 0.0) or 0.0)
    return (pref if pref in ("USDC", "USDT") else "USDC", fallback_total, usdc_bal, usdt_bal)


def probe_optimal_trade_size_quoterv2(
    buy_dex: str,
    sell_dex: str,
    base_sym: str,
    quote_sym: str,
    base_amount_usd: float,
    wallet_balance_usd: float,
    chain_id: int,
    trading_mode: str,
    gas_price_gwei: float,
    eth_price_usdt: float,
    max_trade_size_usd: Optional[float] = None,
    max_gas_price_gwei: Optional[float] = None,
    slippage_pct: Optional[float] = None,
    user_settings: Optional[Dict[str, Any]] = None,
    max_price_impact_pct: Optional[float] = None,
    candidate_sizes_usd: Tuple[float, ...] = (20.0, 50.0, 100.0, 250.0, 500.0),
) -> Optional[Dict[str, Any]]:
    """Probe multiple trade sizes via QuoterV2/DEX quotes, clamped to live wallet balance, to maximize net profit."""
    cap_usd = float(
        max_trade_size_usd
        if max_trade_size_usd is not None
        else getattr(config, "MAX_TRADE_SIZE_USD", getattr(config, "MAX_TRADE_AMOUNT", 500.0))
    )
    if wallet_balance_usd > 0:
        cap_usd = min(cap_usd, float(wallet_balance_usd))
    min_req = float(getattr(config, "MIN_TRADE_AMOUNT", 0.0001))
    if cap_usd < min_req:
        return None

    sizes: List[float] = []
    for raw_sz in (base_amount_usd, *candidate_sizes_usd):
        sz = round(min(cap_usd, float(raw_sz)), 4)
        if sz >= min_req and sz not in sizes:
            sizes.append(sz)
    sizes.sort()
    if not sizes:
        return None

    impact_cap = float(
        max_price_impact_pct
        if max_price_impact_pct is not None
        else (user_settings or {}).get("max_price_impact_pct", getattr(config, "MAX_PRICE_IMPACT_PCT", 1.0))
    )
    symbol_str = f"{base_sym}/{quote_sym}"
    best_result: Optional[Dict[str, Any]] = None

    for sz in sizes:
        try:
            q_map = get_all_dex_quotes(sz, base_sym, quote_sym, chain_id=chain_id, trading_mode=trading_mode)
        except Exception:
            continue
        if not isinstance(q_map, dict) or buy_dex not in q_map or sell_dex not in q_map:
            continue
        bq = q_map[buy_dex]
        sq = q_map[sell_dex]
        chk = _calculate_net_profit(
            trade_amt=sz,
            buy_q=bq,
            sell_q=sq,
            gas_price_gwei=gas_price_gwei,
            eth_price_usdt=eth_price_usdt,
            chain_id=chain_id,
            trading_mode=trading_mode,
            max_gas_price_gwei=max_gas_price_gwei,
            slippage_pct=slippage_pct,
            user_settings=user_settings,
            quote_sym=quote_sym,
            symbol=symbol_str,
        )
        if float(chk.get("max_price_impact_pct", 0.0)) > impact_cap:
            continue
        if best_result is None or float(chk.get("net_profit_usdt", -999.0)) > float(best_result["profit_check"].get("net_profit_usdt", -999.0)):
            best_result = {
                "optimal_amount_usd": sz,
                "profit_check": chk,
                "fresh_quotes": q_map,
            }
    return best_result


def execute_real_trade(
    market: Dict[str, Any],
    custom_amount: Optional[float] = None,
    is_manual: bool = False,
    *,
    user_id: int,
    force_execute: bool = False,
    slippage_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """Execute atomic DEX arbitrage trade with rigorous pre-execution profitability gate.

    Mandatory user_id keyword-only parameter. Rejects execution if user identity or settings are missing.
    """
    if not isinstance(user_id, int) or user_id <= 0:
        return _skip("Missing or invalid user identity for trade execution.")

    # Resolve user-scoped trading configuration (never fallback to global config for user-owned settings)
    user_settings = load_all_bot_settings(user_id=user_id)
    if not user_settings:
        return _skip("Missing required user trading settings; failing closed.")

    if "trading_mode" not in user_settings or "emergency_stop" not in user_settings:
        return _skip("Missing required user trading configuration (trading_mode/emergency_stop); failing closed.")

    global_mode = str(getattr(config, "TRADING_MODE", "MOCK")).upper()
    user_mode = str(user_settings.get("trading_mode") or "").upper()
    if user_mode not in ("MOCK", "TESTNET", "LIVE"):
        return _skip("Invalid user trading_mode; failing closed.")
    mode = user_mode

    # Gate 1a: Effective Emergency stop check
    # - LIVE / TESTNET: blocked by BOTH global config.EMERGENCY_STOP and per-user emergency_stop.
    # - MOCK simulation: controlled by per-user emergency_stop (fails closed if unset).
    if is_effective_emergency_stop(user_settings, mode=mode):
        return _skip("Emergency stop is active")

    # Gate 1b: Live / Testnet arm requirement (explicitly armed in user settings)
    is_armed = bool(user_settings.get("live_trading_armed", False))
    if mode in ("LIVE", "TESTNET") and not is_armed:
        return _skip(f"{mode} trading is not armed. Both trading_mode == {mode} and live_trading_armed == true are required.")

    # Gate 2: Daily loss limit (strictly scoped per user and mode)
    if daily_loss_limit_reached(user_id=user_id, mode=mode):
        return _skip("Daily net loss limit reached")

    # Gate 3: Cooldown (scoped per user)
    now = time.time()
    cooldown = int(getattr(config, "AUTO_TRADE_COOLDOWN", 15))
    user_last_time, user_last_key = _user_last_trade.get(user_id, (0.0, None))
    if not is_manual and (now - user_last_time) < cooldown:
        return _skip(f"Cooldown active ({int(cooldown - (now - user_last_time))}s remaining)")

    # Gate 4: Route availability, router validation & profitability check
    route = market.get("best_route") if "best_route" in market else market
    if not route:
        return _skip("No valid DEX route available")
    eff_force_execute = bool(
        (force_execute or market.get("force_execute") or route.get("force_execute"))
        and is_manual
    )
    eff_slippage_pct = float(
        slippage_pct
        if slippage_pct is not None
        else (route.get("slippage_pct") if route.get("slippage_pct") is not None else user_settings.get("slippage_pct", getattr(config, "SLIPPAGE_PCT", 0.5)))
    )

    # Resolve chain_id & symbol strictly from route or user settings (no global config.SYMBOL/WALLET_ADDRESS fallback)
    raw_cid = route.get("chain_id") if route.get("chain_id") is not None else user_settings.get("chain_id")
    if raw_cid is None:
        return _skip("Missing chain_id in user settings; failing closed.")
    try:
        active_cid = int(raw_cid)
    except (TypeError, ValueError):
        return _skip("Invalid chain_id in user settings; failing closed.")

    if active_cid not in config.CHAIN_REGISTRY:
        return _skip(f"Unsupported chain_id {active_cid}; failing closed.")

    symbol_str = str(route.get("token_pair") or user_settings.get("symbol") or "").strip()
    if not symbol_str or "/" not in symbol_str:
        return _skip("Missing or invalid trading symbol in user settings; failing closed.")

    # Gate 4a: Router validation & uniqueness guard (Phase 8)
    is_routers_valid, router_reason, _ = config.validate_chain_dex_routers(active_cid)
    if not is_routers_valid:
        return _skip(router_reason)

    buy_dex = route.get("buy_dex", "")
    sell_dex = route.get("sell_dex", "")
    if buy_dex and sell_dex:
        if buy_dex == sell_dex:
            return _skip("Arbitrage unavailable: fewer than two valid DEX routers configured.")
        chain_routers = config.CHAIN_REGISTRY.get(active_cid, {}).get("routers", getattr(config, "DEX_ROUTERS", {}))
        buy_r = chain_routers.get(buy_dex, "")
        sell_r = chain_routers.get(sell_dex, "")
        if buy_r and sell_r and buy_r.lower() == sell_r.lower():
            return _skip("Arbitrage unavailable: fewer than two valid DEX routers configured.")

    if mode == "LIVE" and config.is_chain_testnet(active_cid):
        return _skip(f"TRADING_MODE=LIVE cannot execute on testnet chain {active_cid}.")
    if mode == "TESTNET" and not config.is_chain_testnet(active_cid):
        return _skip(f"TRADING_MODE=TESTNET cannot execute on mainnet chain {active_cid}.")

    # Reject immediately if candidate route price impact exceeds maximum tolerance
    passed_impact = float(route.get("max_price_impact_pct", 0.0))
    limit_impact = float(user_settings.get("max_price_impact_pct", getattr(config, "MAX_PRICE_IMPACT_PCT", 1.0)))
    if config.is_chain_testnet(active_cid) or mode == "MOCK":
        limit_impact = max(limit_impact, 3.0)

    if passed_impact > limit_impact:
        return _skip(f"Price impact ({passed_impact:.2f}%) exceeds safety limit ({limit_impact:.2f}%)")

    if not eff_force_execute and route.get("is_illiquid"):
        min_liq_cfg = config.get_min_pool_liquidity_usd(user_settings)
        return _skip(f"ILLIQUID_POOL: Pool liquidity below minimum ${min_liq_cfg:,.2f} USD.")

    if not eff_force_execute and (not route.get("is_profitable", True) or float(route.get("net_profit_usdt", 1.0)) <= 0):
        return _skip(
            "Unprofitable spread: Net profit is zero or negative",
            route=f"{symbol_str} • {buy_dex} -> {sell_dex}" if buy_dex and sell_dex else symbol_str,
            buy_dex=buy_dex,
            sell_dex=sell_dex,
            amount_in=float(custom_amount if custom_amount is not None else route.get("amount_in", 0.0)),
            gross_return_usdt=float(route.get("gross_return_usdt", 0.0)),
            gross_profit_usdt=float(route.get("gross_profit_usdt", 0.0)),
            gas_cost_usdt=float(route.get("gas_cost_usdt", 0.0)),
            slippage_buffer_usdt=round(float(route.get("gross_return_usdt", 0.0)) * (eff_slippage_pct / 100.0), 6),
            slippage_pct=eff_slippage_pct,
            net_profit_usdt=float(route.get("net_profit_usdt", 0.0)),
        )

    # Gate 5: Trade sizing bounds & wallet balance guard (enforced across both MOCK and LIVE/TESTNET)
    min_trade_req = float(getattr(config, "MIN_TRADE_AMOUNT", 0.0001))
    effective_max_trade = _resolve_user_max_trade_amount(user_settings)
    pref_q = symbol_str.split("/")[1].strip().upper() if "/" in symbol_str else "USD"
    funded_sym = pref_q
    if effective_max_trade < min_trade_req:
        return _skip(f"TRADE SIZE LIMIT: Maximum allowed trade (${effective_max_trade:.4f} {funded_sym}) is below minimum (${min_trade_req:.6f} {funded_sym}).")

    if mode in ("LIVE", "TESTNET"):
        from wallet_manager import get_wallet_balances
        user_wallet_addr = str(user_settings.get("wallet_address") or "").strip()
        wb = get_wallet_balances(wallet_address=user_wallet_addr or None, chain_id=active_cid, user_id=user_id)
        pref_q = symbol_str.split("/")[1].strip().upper() if "/" in symbol_str else "USDC"
        funded_sym, funded_stable_bal, usdc_bal, usdt_bal = resolve_funded_stablecoin_balance(wb, preferred_quote_sym=pref_q)
        total_stable_bal = float(wb.get("total_stable_usdt", 0.0) or 0.0)
        stable_bal = max(funded_stable_bal, total_stable_bal) if (usdc_bal <= 0.0 and usdt_bal <= 0.0) else funded_stable_bal
        eth_bal = float(wb.get("eth", 0.0))
        addr = wb.get("wallet_address", "")
        short_addr = f"{addr[:6]}...{addr[-4:]}" if len(addr) >= 10 else addr

        if not wb.get("is_connected") or not addr:
            return _skip("INSUFFICIENT BALANCE: No Web3 wallet connected. Connect your funded wallet to trade.")

        if (usdc_bal < min_trade_req and usdt_bal < min_trade_req) and total_stable_bal < min_trade_req:
            return _skip(
                f"INSUFFICIENT BALANCE: Wallet {short_addr} has ${usdc_bal:.4f} USDC and ${usdt_bal:.4f} USDT "
                f"(Need at least ${min_trade_req:.4f} USDC or USDT). Transaction aborted."
            )

        if eth_bal < 0.0001:
            return _skip(
                f"INSUFFICIENT BALANCE: Wallet has {eth_bal:.6f} ETH for network gas fees "
                f"(Need >= 0.0001 ETH). Transaction aborted."
            )

        req_val = float(custom_amount) if custom_amount is not None else float(route.get("amount_in", user_settings.get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0))))
        if not is_manual and req_val > effective_max_trade:
            req_val = effective_max_trade
        if req_val < min_trade_req:
            return _skip(f"TRADE SIZE LIMIT: Requested amount ${req_val:.6f} {funded_sym} is below minimum (${min_trade_req:.6f} {funded_sym}).")
        if is_manual and req_val > effective_max_trade:
            return _skip(f"TRADE SIZE LIMIT: Requested amount ${req_val:.4f} {funded_sym} exceeds maximum allowed (${effective_max_trade:.4f} {funded_sym}).")

        trade_amt = calculate_dynamic_trade_amount(
            stable_bal,
            requested_amount=req_val,
            max_trade_amount=effective_max_trade,
        )

        if trade_amt <= 0.0 or stable_bal < trade_amt:
            return _skip(
                f"INSUFFICIENT BALANCE: Wallet {short_addr} has ${usdc_bal:.4f} USDC and ${usdt_bal:.4f} USDT "
                f"(Need at least ${min_trade_req:.4f} USDC or USDT). Transaction aborted."
            )
    else:
        req_val = float(custom_amount if custom_amount is not None else route.get("amount_in", user_settings.get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0))))
        if req_val < min_trade_req:
            return _skip(f"TRADE SIZE LIMIT: Requested amount ${req_val:.6f} {funded_sym} is below minimum (${min_trade_req:.6f} {funded_sym}).")
        if req_val > effective_max_trade:
            return _skip(f"TRADE SIZE LIMIT: Requested amount ${req_val:.4f} {funded_sym} exceeds maximum allowed (${effective_max_trade:.4f} {funded_sym}).")
        trade_amt = req_val
        addr = str(user_settings.get("wallet_address") or "").strip()
        stable_bal = 999999.0

    buy_dex = route.get("buy_dex", "")
    sell_dex = route.get("sell_dex", "")

    if buy_dex == sell_dex:
        return _skip("Arbitrage unavailable: fewer than two valid DEX routers configured.")

    chain_routers = config.CHAIN_REGISTRY.get(active_cid, {}).get("routers", getattr(config, "DEX_ROUTERS", {}))
    buy_r = chain_routers.get(buy_dex, "")
    sell_r = chain_routers.get(sell_dex, "")
    if buy_r and sell_r and buy_r.lower() == sell_r.lower():
        return _skip("Arbitrage unavailable: fewer than two valid DEX routers configured.")
    if mode in ("LIVE", "TESTNET"):
        contract_addr_chk = resolve_user_contract_address(user_settings, active_cid)
        for leg_dex in (buy_dex, sell_dex):
            if config.is_v3_dex(leg_dex, chain_id=active_cid) and not is_v3_execution_ready(
                leg_dex,
                chain_id=active_cid,
                user_settings=user_settings,
                contract_address=contract_addr_chk,
            ):
                return _skip(f"QUOTE_ONLY: {leg_dex} requires a configured V3-enabled DexArbitrage contract or V3ToV2RouterAdapter on chain {active_cid}.")

    # ============================================================
    # Gate 6+7+8: FRESH QUOTE + FULL PROFIT RECALCULATION
    # This is the core fix — recalculate everything at execution time,
    # never trust stale quote from the polling cycle.
    # ============================================================
    print(f"[PROFIT CHECK] Fetching fresh quote for ${trade_amt:.4f} {funded_sym} on {buy_dex} -> {sell_dex}...", flush=True)

    parts = symbol_str.split("/")
    base_sym = parts[0] if len(parts) > 0 else "WETH"
    quote_sym = parts[1] if len(parts) > 1 else "USDT"

    if (
        not is_manual
        and mode == "LIVE"
        and "Mock" not in type(get_all_dex_quotes).__name__
        and stable_bal > trade_amt
        and effective_max_trade > trade_amt
    ):
        try:
            probe_eth_ref = float(route.get("eth_price_usdt") or _resolve_eth_ref_price(active_cid, base_sym=base_sym))
            probe_gas = estimate_arbitrage_gas_cost_usd(probe_eth_ref, chain_id=active_cid)
            probed = probe_optimal_trade_size_quoterv2(
                buy_dex=buy_dex,
                sell_dex=sell_dex,
                base_sym=base_sym,
                quote_sym=quote_sym,
                base_amount_usd=trade_amt,
                wallet_balance_usd=stable_bal,
                chain_id=active_cid,
                trading_mode=mode,
                gas_price_gwei=probe_gas["gas_price_gwei"],
                eth_price_usdt=probe_eth_ref,
                max_trade_size_usd=effective_max_trade,
                max_gas_price_gwei=config.get_max_gas_price_gwei(user_settings),
                slippage_pct=eff_slippage_pct,
                user_settings=user_settings,
            )
            if probed and float(probed["profit_check"].get("net_profit_usdt", 0.0)) > 0:
                trade_amt = float(probed["optimal_amount_usd"])
        except Exception:
            pass

    try:
        if mode != global_mode:
            fresh_quotes = get_all_dex_quotes(trade_amt, base_sym, quote_sym, chain_id=active_cid, trading_mode=mode)
        else:
            fresh_quotes = get_all_dex_quotes(trade_amt, base_sym, quote_sym, chain_id=active_cid)
    except Exception as exc:
        return _skip(f"Failed to fetch fresh DEX quotes: {exc}")

    if buy_dex not in fresh_quotes or sell_dex not in fresh_quotes:
        return _skip(f"Required DEXes {buy_dex}, {sell_dex} not available in fresh quote")

    fresh_buy_q = fresh_quotes[buy_dex]
    fresh_sell_q = fresh_quotes[sell_dex]

    if not eff_force_execute:
        min_liq_cfg = config.get_min_pool_liquidity_usd(user_settings)
        if min_liq_cfg > 0.0:
            fb_liq = resolve_quote_pool_liquidity_usd(fresh_buy_q)
            fs_liq = resolve_quote_pool_liquidity_usd(fresh_sell_q)
            if (fb_liq is not None and fb_liq < min_liq_cfg) or (fs_liq is not None and fs_liq < min_liq_cfg):
                seen_min = min([v for v in (fb_liq, fs_liq) if v is not None] or [0.0])
                return _skip(
                    f"ILLIQUID_POOL: Fresh pool liquidity (${seen_min:,.2f}) below minimum ${min_liq_cfg:,.2f} USD.",
                    route=f"{symbol_str} • {buy_dex} -> {sell_dex}",
                    buy_dex=buy_dex,
                    sell_dex=sell_dex,
                    amount_in=trade_amt,
                )

    # Validate that the spread still exists (sell price > buy price) unless force_execute live test override is set
    if not eff_force_execute and fresh_sell_q["spot_price"] <= fresh_buy_q["spot_price"]:
        return _skip(
            f"INSUFFICIENT_PROFIT: Spread disappeared — "
            f"{buy_dex} ${fresh_buy_q['spot_price']:.2f} vs {sell_dex} ${fresh_sell_q['spot_price']:.2f}",
            route=f"{symbol_str} • {buy_dex} -> {sell_dex}",
            buy_dex=buy_dex,
            sell_dex=sell_dex,
            amount_in=trade_amt,
            slippage_pct=eff_slippage_pct,
        )

    fresh_spread_pct = (
        ((fresh_sell_q["spot_price"] - fresh_buy_q["spot_price"]) / fresh_buy_q["spot_price"]) * 100.0
        if fresh_buy_q["spot_price"] > 0 else 0.0
    )
    if not eff_force_execute and should_skip_high_fee_v2_route(buy_dex, sell_dex, fresh_spread_pct):
        min_v2_sp = float(getattr(config, "HIGH_FEE_V2_MIN_SPREAD_PCT", 1.20))
        return _skip(
            f"HIGH_FEE_V2_SKIPPED: {buy_dex}->{sell_dex} spread ({fresh_spread_pct:.2f}%) "
            f"does not exceed {min_v2_sp:.2f}% required to overcome 0.30%/leg V2 fees."
        )
    max_spread_cap = get_max_realistic_spread_pct(mode=mode)
    if is_spread_capped_pair(symbol_str) and fresh_spread_pct > max_spread_cap:
        return _skip(
            f"UNREALISTIC_SPREAD_GUARD: Spread {fresh_spread_pct:.2f}% exceeds {max_spread_cap:.1f}% sanity cap on {symbol_str}."
        )

    # Get fresh gas and ETH price
    from dex_engine import estimate_arbitrage_gas_cost_usd
    if base_sym.upper() in ("WETH", "ETH"):
        avg_eth_price = (fresh_buy_q["spot_price"] + fresh_sell_q["spot_price"]) / 2.0
    else:
        avg_eth_price = float(route.get("eth_price_usdt") or _resolve_eth_ref_price(active_cid, base_sym=base_sym))
    gas_info = estimate_arbitrage_gas_cost_usd(avg_eth_price, chain_id=active_cid)
    fresh_gas_gwei = gas_info["gas_price_gwei"]

    # Full net profit recalculation with fresh data (aligned identically with _build_unified_quote_payload)
    effective_gas_ceiling = config.get_max_gas_price_gwei(user_settings)
    profit_check = _calculate_net_profit(
        trade_amt=trade_amt,
        buy_q=fresh_buy_q,
        sell_q=fresh_sell_q,
        gas_price_gwei=fresh_gas_gwei,
        eth_price_usdt=avg_eth_price,
        chain_id=active_cid,
        trading_mode=mode,
        max_gas_price_gwei=effective_gas_ceiling,
        gas_cost_override_usd=gas_info.get("l2_gas_cost_usd", gas_info.get("gas_cost_usd")),
        slippage_pct=eff_slippage_pct,
        user_settings=user_settings,
    )

    print(
        f"[PROFIT CHECK] Gross=${profit_check['gross_profit_usdt']:.6f} "
        f"Gas=${profit_check['gas_cost_usdt']:.6f} "
        f"Net=${profit_check['net_profit_usdt']:.6f} "
        f"Profitable={profit_check['is_profitable']} Force={eff_force_execute}",
        flush=True
    )

    # Gate 8: Net profit must exceed dynamic required net profit (unless explicit manual force_execute live test override is active)
    min_profit_threshold = compute_required_net_profit_usdt(
        trade_amt,
        user_settings=user_settings,
        trading_mode=mode,
    )

    if not eff_force_execute and (not profit_check.get("is_profitable") or float(profit_check.get("net_profit_usdt", 0.0)) <= 0 or float(profit_check.get("net_profit_usdt", 0.0)) < min_profit_threshold):
        reason = profit_check.get("skip_reason") or f"INSUFFICIENT_PROFIT: Net profit (${profit_check.get('net_profit_usdt', 0.0):.6f} USDT) is not above threshold (${min_profit_threshold:.6f} USDT)"
        print(f"[PROFIT CHECK] BLOCKED: {reason}", flush=True)
        return _skip(reason,
                     route=f"{symbol_str} • {buy_dex} -> {sell_dex}",
                     buy_dex=buy_dex,
                     sell_dex=sell_dex,
                     amount_in=trade_amt,
                     gross_return_usdt=profit_check.get("usdt_out", 0.0),
                     gross_profit_usdt=profit_check["gross_profit_usdt"],
                     gas_cost_usdt=profit_check["gas_cost_usdt"],
                     slippage_cost_usdt=profit_check["slippage_cost_usdt"],
                     slippage_buffer_usdt=profit_check.get("slippage_buffer_usdt", 0.0),
                     slippage_pct=eff_slippage_pct,
                     net_profit_usdt=profit_check["net_profit_usdt"],
                     net_profit_pct=profit_check["net_profit_pct"])

    # Gate 9: Gas ceiling
    if not profit_check["is_gas_acceptable"] or fresh_gas_gwei > effective_gas_ceiling:
        return _skip(f"Gas price {fresh_gas_gwei:.2f} Gwei exceeds ceiling {effective_gas_ceiling:.2f} Gwei")

    # Gate 10: Price impact limit
    max_impact = max(profit_check["max_price_impact_pct"], float(route.get("max_price_impact_pct", 0.0)))
    limit_impact = float(user_settings.get("max_price_impact_pct", getattr(config, "MAX_PRICE_IMPACT_PCT", 1.0)))
    if config.is_chain_testnet(active_cid) or mode == "MOCK":
        limit_impact = max(limit_impact, 3.0)

    if max_impact > limit_impact:
        return _skip(f"Price impact ({max_impact:.2f}%) exceeds safety limit ({limit_impact:.2f}%)")

    # Gate 11: Duplicate trigger guard (scoped per user)
    route_key = f"{buy_dex}->{sell_dex}"
    if not is_manual and route_key == user_last_key and (now - user_last_time) < (cooldown * 2):
        return _skip("Duplicate route suppression")

    # Gate 12: Token Allowance Check
    contract_addr = resolve_user_contract_address(user_settings, active_cid)
    if mode in ("LIVE", "TESTNET") and contract_addr and not getattr(config, "PRIVATE_KEY", "").strip():
        from wallet_manager import check_token_allowance
        token_to_spend = "USDT" if "USDT" in symbol_str else "USDC"
        allowance = check_token_allowance(addr, contract_addr, token_to_spend, chain_id=active_cid)
        if allowance < trade_amt and not route.get("allow_unsigned_tx"):
            return _skip(
                f"TOKEN ALLOWANCE REQUIRED: Approve DexArbitrage contract "
                f"({contract_addr[:6]}...{contract_addr[-4:]}) "
                f"to spend ${trade_amt:.4f} {token_to_spend}."
            )

    # Gate 13: Build the execution route with fresh verified data and dispatch
    execution_route = {
        **route,
        "user_id": user_id,
        "chain_id": active_cid,
        "trading_mode": mode,
        "live_trading_armed": is_armed,
        "contract_address": contract_addr,
        "allow_unsigned_tx": bool(route.get("allow_unsigned_tx", False)),
        "force_execute": eff_force_execute,
        "slippage_pct": eff_slippage_pct,
        "amount_in": trade_amt,
        "weth_amount": profit_check["weth_out"],
        "gross_return_usdt": round(profit_check["usdt_out"], 6),
        "gross_profit_usdt": profit_check["gross_profit_usdt"],
        "gas_cost_usdt": profit_check["gas_cost_usdt"],
        "slippage_cost_usdt": profit_check["slippage_cost_usdt"],
        "slippage_buffer_usdt": profit_check.get("slippage_buffer_usdt", 0.0),
        "net_profit_usdt": profit_check["net_profit_usdt"],
        "net_profit_percent": profit_check["net_profit_pct"],
        "buy_price_impact_pct": profit_check["buy_impact_pct"],
        "sell_price_impact_pct": profit_check["sell_impact_pct"],
        "max_price_impact_pct": max_impact,
        "min_output_usdt": profit_check["min_usdt_out"],
        "is_profitable": bool(profit_check.get("is_profitable") or eff_force_execute),
        "is_gas_acceptable": True,
        "verified_at_execution": True,
        "token_pair": symbol_str,
        "eth_price_usdt": avg_eth_price,
        "detected_at_ms": float(route.get("timestamp", 0.0)),
    }

    result = execute_atomic_trade(execution_route, is_manual=is_manual)

    # Gate 14: Record profit ONLY after confirmed on-chain transaction success AND net_profit > 0
    if result.get("success"):
        _user_last_trade[user_id] = (now, route_key)
        trade_data = result.get("trade", {})
        if trade_data:
            # Enrich with verified execution-time profit figures
            trade_data["price_impact"] = max_impact
            trade_data["slippage"] = float(user_settings.get("slippage_pct", getattr(config, "SLIPPAGE_PCT", 0.5)))
            trade_data["verified_gross_profit"] = profit_check["gross_profit_usdt"]
            trade_data["verified_gas_cost"] = profit_check["gas_cost_usdt"]
            trade_data["verified_net_profit"] = profit_check["net_profit_usdt"]
            trade_data["user_id"] = user_id

            result["quote_symbol"] = quote_sym
            result["funding_token"] = funded_sym
            # Final safety check: NEVER record a negative trade as successful unless force_execute live test override is set
            actual_net = float(trade_data.get("net_profit", profit_check["net_profit_usdt"]))
            if actual_net <= 0 and not eff_force_execute:
                print(f"[TRADE BLOCKED] Net profit is negative or zero (${actual_net:.6f} {funded_sym}). Not saving as confirmed.", flush=True)
                trade_data["status"] = "FAILED"
                result["success"] = False
                result["status"] = "INSUFFICIENT_PROFIT"
                result["message"] = f"Trade aborted: Net profit was not positive (${actual_net:.6f} {funded_sym})."
            else:
                if mode == "MOCK":
                    trade_data["status"] = "SIMULATED"
                    trade_data["tx_hash"] = ""
                else:
                    trade_data["status"] = "CONFIRMED"
                tx_hash = trade_data.get("tx_hash") or result.get("tx_hash")
                if tx_hash:
                    print(f"[TRADE CONFIRMED] tx={tx_hash} net_profit=${actual_net:.6f} {funded_sym}", flush=True)
                else:
                    print(f"[TRADE SIMULATED] net_profit=${actual_net:.6f} {funded_sym} (paper mode, no on-chain tx)", flush=True)
                save_trade(trade_data, user_id=user_id)
                if mode != "MOCK":
                    send_trade_email_async({
                        **trade_data,
                        "chain_id": active_cid,
                        "spread_pct": float(route.get("spread_pct", 0.0)),
                        "net_profit": actual_net,
                    })
    else:
        print(f"[TRADE FAILED] {result.get('message', 'Unknown error')} — NOT recording profit.", flush=True)
        if result.get("status") in ("REVERTED", "FAILED") and result.get("tx_hash"):
            gas_lost = float(result.get("gas_cost_usdt", 0.0))
            fail_payload = {
                "user_id": user_id,
                "tx_hash": result["tx_hash"], "chain_id": active_cid, "buy_dex": buy_dex, "sell_dex": sell_dex,
                "token_pair": symbol_str, "amount_in": trade_amt, "amount_out": trade_amt,
                "gross_profit": 0.0, "net_profit": -gas_lost, "gas_used": int(result.get("gas_used", 0)),
                "gas_cost_usdt": gas_lost, "status": "FAILED", "mode": mode,
            }
            save_trade(fail_payload, user_id=user_id)
            if mode != "MOCK":
                send_trade_email_async({
                    **fail_payload,
                    "spread_pct": float(route.get("spread_pct", 0.0)),
                    "reason": str(result.get("message") or result.get("status") or "Execution reverted/failed"),
                })
        elif mode != "MOCK" and result.get("status") in ("EXECUTION_ERROR", "TX_FAILED", "REVERTED", "FAILED"):
            gas_lost = float(result.get("gas_cost_usdt", 0.0))
            send_trade_email_async({
                "status": str(result.get("status") or "FAILED"),
                "chain_id": active_cid,
                "buy_dex": buy_dex,
                "sell_dex": sell_dex,
                "token_pair": symbol_str,
                "amount_in": trade_amt,
                "spread_pct": float(route.get("spread_pct", 0.0)),
                "gas_cost_usdt": gas_lost,
                "net_profit": -gas_lost,
                "tx_hash": str(result.get("tx_hash") or ""),
                "reason": str(result.get("message") or "Critical live execution failure"),
            })

    return result


# ============================================================
# EVENT-DRIVEN IN-MEMORY SPREAD CHECK & DISPATCH (MILLISECOND HOT PATH)
# ============================================================

def invalidate_market_cache(chain_id: Optional[int] = None, pair_str: Optional[str] = None) -> int:
    """Evict stale _MARKET_CACHE entries immediately when an on-chain V3 Swap event arrives."""
    removed = 0
    cid_prefix = f"{int(chain_id)}_" if chain_id is not None else ""
    for k in list(_MARKET_CACHE.keys()):
        if cid_prefix and not k.startswith(cid_prefix):
            continue
        if pair_str and ("MULTI" not in k) and (pair_str not in k):
            continue
        _MARKET_CACHE.pop(k, None)
        removed += 1
    return removed


def seed_in_memory_pair_quotes(
    chain_id: int,
    pair_str: str,
    quotes_map: Dict[str, Dict[str, Any]],
) -> None:
    """Seed or merge per-DEX quotes into the in-memory book used by event-driven checks."""
    if not pair_str or not isinstance(quotes_map, dict):
        return
    with _EVENT_QUOTE_LOCK:
        cur = dict(_IN_MEMORY_PAIR_QUOTES.get((int(chain_id), str(pair_str))) or {})
        cur.update({k: dict(v) for k, v in quotes_map.items() if isinstance(v, dict)})
        _IN_MEMORY_PAIR_QUOTES[(int(chain_id), str(pair_str))] = cur


def evaluate_swap_event_in_memory(
    swap_event: Dict[str, Any],
    trade_amount: Optional[float] = None,
    trading_mode: str = "LIVE",
    user_settings: Optional[Dict[str, Any]] = None,
    base_quotes: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Immediately evaluate cross-DEX arbitrage spread in memory upon a V3 Swap event (0 RPC poll wait)."""
    t_start = time.perf_counter()
    if not isinstance(swap_event, dict):
        return {"triggered": False, "reason": "INVALID_EVENT", "latency_ms": 0.0}

    cid = int(swap_event.get("chain_id", getattr(config, "CHAIN_ID", 42161)))
    pair_str = str(swap_event.get("pair") or "").strip()
    dex_name = str(swap_event.get("dex") or "").strip()
    if not pair_str or "/" not in pair_str:
        return {"triggered": False, "reason": "MISSING_PAIR", "latency_ms": 0.0}

    invalidate_market_cache(chain_id=cid)
    base_sym, quote_sym = pair_str.split("/", 1)
    u_cfg = user_settings or {}
    eff_amt = float(
        trade_amount
        if trade_amount is not None
        else u_cfg.get("trade_amount", getattr(config, "DEFAULT_TRADE_AMOUNT", 5.0))
    )
    eff_amt = max(eff_amt, float(getattr(config, "MIN_TRADE_AMOUNT", 0.0001)))
    eff_amt = min(eff_amt, _resolve_user_max_trade_amount(u_cfg))

    with _EVENT_QUOTE_LOCK:
        merged_quotes: Dict[str, Dict[str, Any]] = dict(_IN_MEMORY_PAIR_QUOTES.get((cid, pair_str)) or {})
    if isinstance(base_quotes, dict):
        for k, v in base_quotes.items():
            if isinstance(v, dict):
                merged_quotes[k] = dict(v)

    try:
        from dex_engine import get_live_v3_swap_quotes
        for k, v in get_live_v3_swap_quotes(pair_str, chain_id=cid).items():
            if isinstance(v, dict):
                merged_quotes[k] = dict(v)
    except Exception:
        pass

    ev_quote = swap_event.get("quote")
    if isinstance(ev_quote, dict) and dex_name:
        merged_quotes[dex_name] = dict(ev_quote)

    seed_in_memory_pair_quotes(cid, pair_str, merged_quotes)

    if len(merged_quotes) < 2:
        latency_ms = round((time.perf_counter() - t_start) * 1000.0, 3)
        return {
            "triggered": True,
            "pair": pair_str,
            "dex": dex_name,
            "chain_id": cid,
            "executable": False,
            "reason": "INSUFFICIENT_QUOTES",
            "quote_count": len(merged_quotes),
            "latency_ms": latency_ms,
            "best_route": None,
        }

    chain_entry = config.CHAIN_REGISTRY.get(cid, {})
    is_valid, r_reason, _ = config.validate_chain_dex_routers(cid)
    global_mode = str(getattr(config, "TRADING_MODE", "MOCK")).upper()
    mode = str(trading_mode or global_mode).upper()
    eth_ref = _resolve_eth_ref_price(cid) if "WETH" not in pair_str.upper() else None

    eval_res = _evaluate_single_pair(
        base_sym=base_sym.strip(),
        quote_sym=quote_sym.strip(),
        active_symbol=pair_str,
        trade_amount=eff_amt,
        chain_id_val=cid,
        chain_name_val=chain_entry.get("name", getattr(config, "DEFAULT_CHAIN", "arbitrum")),
        chain_label_val=chain_entry.get("label", "Arbitrum One"),
        mode=mode,
        global_mode=global_mode,
        router_reason=r_reason,
        is_routers_valid=is_valid,
        eth_ref_price=eth_ref,
        max_trade_amount=_resolve_user_max_trade_amount(u_cfg),
        pre_fetched_quotes=merged_quotes,
        user_settings=u_cfg,
    )

    best_route = (eval_res or {}).get("best_route") or {}
    net_profit = float(best_route.get("net_profit_usdt", 0.0)) if best_route else 0.0
    max_impact = float(best_route.get("max_price_impact_pct", 0.0)) if best_route else 0.0
    min_net_req = compute_required_net_profit_usdt(trade_amount, user_settings=user_settings, trading_mode=mode)
    max_impact_cap = float(getattr(config, "MAX_PRICE_IMPACT_PCT", 1.0))

    meets_profit = bool(best_route) and bool(best_route.get("is_profitable")) and (net_profit >= min_net_req)
    meets_impact = bool(best_route) and (max_impact <= max_impact_cap)
    is_exec = (
        bool(eval_res)
        and meets_profit
        and meets_impact
        and not bool(best_route.get("unrealistic_spread_guard"))
        and best_route.get("execution_status", "EXECUTABLE") == "EXECUTABLE"
    )

    ev_perf = swap_event.get("received_perf_ms")
    total_latency_ms = (
        round((time.perf_counter() * 1000.0) - float(ev_perf), 3)
        if ev_perf
        else round((time.perf_counter() - t_start) * 1000.0, 3)
    )
    return {
        "triggered": True,
        "pair": pair_str,
        "dex": dex_name,
        "chain_id": cid,
        "executable": is_exec,
        "meets_min_profit": meets_profit,
        "meets_price_impact": meets_impact,
        "net_profit_usdt": net_profit,
        "max_price_impact_pct": max_impact,
        "min_net_profit_required": min_net_req,
        "max_price_impact_allowed": max_impact_cap,
        "best_route": best_route or None,
        "market_data": eval_res,
        "latency_ms": max(0.0, total_latency_ms),
    }


def trigger_event_driven_arbitrage_check(
    swap_event: Dict[str, Any],
    auto_execute: bool = False,
    user_id: int = 0,
    trade_amount: Optional[float] = None,
    trading_mode: str = "LIVE",
    user_settings: Optional[Dict[str, Any]] = None,
    base_quotes: Optional[Dict[str, Dict[str, Any]]] = None,
    min_pga_cooldown_sec: float = 0.125,
) -> Dict[str, Any]:
    """Handle an incoming WS Swap event: evaluate spread in-memory and optionally dispatch execution."""
    check = evaluate_swap_event_in_memory(
        swap_event,
        trade_amount=trade_amount,
        trading_mode=trading_mode,
        user_settings=user_settings,
        base_quotes=base_quotes,
    )
    if not check.get("triggered"):
        return {**check, "executed": False}

    best = check.get("best_route") or {}
    if not best:
        return {**check, "executed": False, "reason": check.get("reason", "NO_ROUTE")}
    if best.get("unrealistic_spread_guard"):
        return {**check, "executed": False, "reason": "UNREALISTIC_SPREAD_GUARD"}
    if not check.get("meets_price_impact"):
        return {**check, "executed": False, "reason": "PRICE_IMPACT_EXCEEDED"}
    if best.get("is_illiquid"):
        return {**check, "executed": False, "reason": "ILLIQUID_POOL"}
    if not check.get("meets_min_profit"):
        return {**check, "executed": False, "reason": "BELOW_LIVE_MIN_NET_PROFIT_USDT"}
    if best.get("execution_status") == "QUOTE_ONLY":
        return {**check, "executed": False, "reason": "QUOTE_ONLY"}

    if not auto_execute:
        return {**check, "executed": False, "reason": "EVALUATION_ONLY"}

    u_cfg = user_settings or {}
    if isinstance(user_id, int) and user_id > 0:
        if bool(u_cfg.get("emergency_stop", True)):
            return {**check, "executed": False, "reason": "EMERGENCY_STOP"}
    elif getattr(config, "EMERGENCY_STOP", True):
        return {**check, "executed": False, "reason": "EMERGENCY_STOP"}

    cid = int(check["chain_id"])
    pair_str = str(check["pair"])
    with _EVENT_EXEC_LOCK:
        now = time.monotonic()
        last_ts = _LAST_EVENT_EXEC_TS.get((cid, pair_str), 0.0)
        if min_pga_cooldown_sec > 0 and (now - last_ts) < min_pga_cooldown_sec:
            return {**check, "executed": False, "reason": "PGA_CADENCE_COOLDOWN"}
        _LAST_EVENT_EXEC_TS[(cid, pair_str)] = now

    exec_res = execute_real_trade(
        check["market_data"],
        custom_amount=trade_amount,
        is_manual=False,
        user_id=user_id,
    )
    return {
        **check,
        "executed": bool(exec_res.get("success")),
        "execution_result": exec_res,
        "reason": exec_res.get("status", "DISPATCHED"),
    }


def start_event_driven_scanner(
    chain_id: int = 42161,
    auto_execute: bool = False,
    user_id: int = 0,
    trade_amount: Optional[float] = None,
    trading_mode: str = "LIVE",
    user_settings: Optional[Dict[str, Any]] = None,
):
    """Start the Arbitrum WS V3 Swap listener wired directly to trigger_event_driven_arbitrage_check."""
    from dex_engine import start_arbitrum_swap_listener

    def _on_swap(ev: Dict[str, Any]) -> None:
        trigger_event_driven_arbitrage_check(
            ev,
            auto_execute=auto_execute,
            user_id=user_id,
            trade_amount=trade_amount,
            trading_mode=trading_mode,
            user_settings=user_settings,
        )

    return start_arbitrum_swap_listener(chain_id=chain_id, on_swap=_on_swap)


def stop_event_driven_scanner(timeout: float = 2.0) -> None:
    """Stop the event-driven Arbitrum WS V3 Swap listener cleanly."""
    from dex_engine import stop_arbitrum_swap_listener
    stop_arbitrum_swap_listener(timeout=timeout)

