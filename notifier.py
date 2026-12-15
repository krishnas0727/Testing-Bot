"""Non-blocking Gmail SMTP Trade Alert Notifier for ArbiPulse.

Uses Python's built-in ``smtplib.SMTP_SSL("smtp.gmail.com", 465)`` and
``email.message.EmailMessage`` inside a background daemon thread so alert
delivery adds zero blocking latency to live arbitrage execution.
"""
import os
import smtplib
import threading
import time
from email.message import EmailMessage
from typing import Any, Dict, Optional

import config
from database import format_ist_timestamp


def get_email_config() -> Dict[str, Any]:
    """Read Gmail SMTP alert configuration from environment variables."""
    enabled_raw = str(os.getenv("NOTIFY_EMAIL_ENABLED", "false") or "false").strip().lower()
    enabled = enabled_raw in ("1", "true", "yes", "on")
    sender = str(os.getenv("SMTP_SENDER_EMAIL", "") or "").strip()
    app_password = str(os.getenv("SMTP_APP_PASSWORD", "") or "").strip()
    recipient = str(os.getenv("NOTIFY_RECIPIENT_EMAIL", "") or sender).strip()
    host = str(os.getenv("SMTP_HOST", "smtp.gmail.com") or "smtp.gmail.com").strip()
    try:
        port = int(os.getenv("SMTP_PORT", "465") or "465")
    except (TypeError, ValueError):
        port = 465
    return {
        "enabled": enabled,
        "sender_email": sender,
        "app_password": app_password,
        "recipient_email": recipient,
        "smtp_host": host,
        "smtp_port": port,
    }


def is_email_notifications_enabled() -> bool:
    """Return True when email notifications are explicitly enabled via NOTIFY_EMAIL_ENABLED."""
    return bool(get_email_config().get("enabled", False))


def _resolve_explorer_tx_url(chain_id: int, tx_hash: str) -> str:
    clean_hash = str(tx_hash or "").strip()
    chain_info = config.CHAIN_REGISTRY.get(int(chain_id), {}) if hasattr(config, "CHAIN_REGISTRY") else {}
    explorer = str(chain_info.get("explorer") or "https://arbiscan.io").rstrip("/")
    if clean_hash and clean_hash.startswith("0x") and len(clean_hash) >= 10:
        return f"{explorer}/tx/{clean_hash}"
    return f"{explorer}/tx/pending"


def build_trade_email(
    trade_data: Dict[str, Any],
    *,
    sender_email: str = "",
    recipient_email: str = "",
    is_test: bool = False,
) -> EmailMessage:
    """Construct a clean plain-text trade execution alert EmailMessage with IST timestamp & Arbiscan link."""
    data = dict(trade_data or {})
    status = str(data.get("status") or ("TEST" if is_test else "CONFIRMED")).upper()
    is_failure = status in ("FAILED", "REVERTED", "CRITICAL_FAILURE", "ERROR", "INSUFFICIENT_PROFIT")
    timestamp_ist = str(data.get("timestamp_ist") or format_ist_timestamp(data.get("timestamp_epoch")))
    pair = str(data.get("token_pair") or data.get("pair") or "WETH/USDC")
    buy_dex = str(data.get("buy_dex") or "Uniswap_V3")
    sell_dex = str(data.get("sell_dex") or "PancakeSwap_V3")
    route_str = f"{buy_dex} -> {sell_dex}"

    amount_in = float(data.get("amount_in") or 0.0)
    spread_pct = data.get("spread_pct")
    if spread_pct is None:
        buy_p = float(data.get("buy_price") or 0.0)
        sell_p = float(data.get("sell_price") or 0.0)
        spread_pct = ((sell_p - buy_p) / buy_p * 100.0) if (buy_p > 0 and sell_p > 0) else 0.0
    spread_pct_f = float(spread_pct or 0.0)

    gas_cost = float(data.get("gas_cost_usdt") if data.get("gas_cost_usdt") is not None else (data.get("verified_gas_cost") or 0.0))
    net_profit = float(
        data.get("net_profit")
        if data.get("net_profit") is not None
        else (data.get("verified_net_profit") if data.get("verified_net_profit") is not None else (data.get("net_profit_usdt") or 0.0))
    )
    chain_id = int(data.get("chain_id") or 42161)
    tx_hash = str(data.get("tx_hash") or "").strip()
    explorer_link = _resolve_explorer_tx_url(chain_id, tx_hash) if tx_hash else "N/A"
    failure_reason = str(data.get("reason") or data.get("error") or data.get("message") or "").strip()

    net_sign = "+" if net_profit >= 0 else "-"
    if is_test:
        subject = f"[ArbiPulse TEST] Gmail SMTP Alert Verification ({pair})"
    elif is_failure:
        subject = f"[ArbiPulse ALERT - {status}] {pair} ({route_str})"
    else:
        subject = f"[ArbiPulse LIVE TRADE] {pair} Net {net_sign}${abs(net_profit):.4f} USDT ({route_str})"

    lines = [
        "ArbiPulse Trade Alert Notification",
        "=" * 40,
        f"Timestamp (IST) : {timestamp_ist}",
        f"Status          : {status}",
        f"Chain ID        : {chain_id}",
        f"Pair            : {pair}",
        f"Route           : {route_str}",
        f"Trade Size      : ${amount_in:.4f} USDT",
        f"Gross Spread %  : {spread_pct_f:.4f}%",
        f"Gas Cost        : ${gas_cost:.4f} USDT",
        f"Net Profit      : {net_sign}${abs(net_profit):.4f} USDT",
        f"Transaction Hash: {tx_hash or 'N/A'}",
        f"Arbiscan Link   : {explorer_link}",
    ]
    if is_failure and failure_reason:
        lines.append(f"Failure Details : {failure_reason}")
    if is_test:
        lines.extend([
            "",
            "This is a test alert triggered from ArbiPulse Web3 & Protocol Settings.",
        ])

    msg = EmailMessage()
    msg["Subject"] = subject
    if sender_email:
        msg["From"] = sender_email
    if recipient_email:
        msg["To"] = recipient_email
    msg.set_content("\n".join(lines) + "\n")
    return msg


def send_trade_email_sync(
    trade_data: Dict[str, Any],
    *,
    force: bool = False,
    is_test: bool = False,
) -> Dict[str, Any]:
    """Send a trade alert email over Gmail SMTP_SSL (port 465). Returns structured status dict."""
    cfg = get_email_config()
    if not force and not cfg["enabled"]:
        return {
            "success": False,
            "skipped": True,
            "message": "Email notifications disabled (set NOTIFY_EMAIL_ENABLED=true in .env).",
        }

    sender = cfg["sender_email"]
    app_password = cfg["app_password"]
    recipient = cfg["recipient_email"]
    if not sender or not app_password or not recipient:
        missing = []
        if not sender:
            missing.append("SMTP_SENDER_EMAIL")
        if not app_password:
            missing.append("SMTP_APP_PASSWORD")
        if not recipient:
            missing.append("NOTIFY_RECIPIENT_EMAIL")
        return {
            "success": False,
            "skipped": False,
            "message": f"Missing SMTP environment configuration: {', '.join(missing)}.",
        }

    msg = build_trade_email(
        trade_data,
        sender_email=sender,
        recipient_email=recipient,
        is_test=is_test,
    )
    t0 = time.perf_counter()
    try:
        with smtplib.SMTP_SSL(cfg["smtp_host"], int(cfg["smtp_port"]), timeout=10) as server:
            server.login(sender, app_password)
            server.send_message(msg)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "success": True,
            "recipient": recipient,
            "subject": str(msg["Subject"]),
            "latency_ms": elapsed_ms,
            "message": f"Alert email delivered to {recipient} ({elapsed_ms} ms).",
        }
    except Exception as exc:
        err_str = str(exc)
        print(f"[EMAIL NOTIFIER ERROR] Failed sending alert to {recipient}: {err_str}", flush=True)
        return {
            "success": False,
            "recipient": recipient,
            "message": f"SMTP delivery failed: {err_str}",
        }


def send_trade_email_async(
    trade_data: Dict[str, Any],
    *,
    force: bool = False,
    is_test: bool = False,
) -> Optional[threading.Thread]:
    """Dispatch trade alert email in a background daemon thread (zero execution-path latency)."""
    if not force and not is_email_notifications_enabled():
        return None
    payload = dict(trade_data or {})

    def _worker() -> None:
        try:
            send_trade_email_sync(payload, force=force, is_test=is_test)
        except Exception as exc:
            print(f"[EMAIL NOTIFIER THREAD ERROR] {exc}", flush=True)

    t = threading.Thread(target=_worker, name="TradeEmailNotifier", daemon=True)
    t.start()
    return t
