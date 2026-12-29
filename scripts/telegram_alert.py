"""Telegram alerts for Pivot Signal changes in the Walls tab."""

import logging
from typing import Optional

import requests

from scripts import config

logger = logging.getLogger(__name__)

TELEGRAM_BOT_TOKEN = config.TELEGRAM_BOT_TOKEN
TELEGRAM_CHAT_ID = config.TELEGRAM_CHAT_ID

def _send_message(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.debug("Telegram not configured, skipping alert")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=5)
        resp.raise_for_status()
        return True
    except Exception as e:
        logger.warning("Telegram alert failed: %s", e)
        return False

# Simple state to avoid duplicate alerts
_last_alerts = {}

def maybe_send_pivot_alert(ticker: str, signal: Optional[str], spot: Optional[float], support: Optional[float] = None, resistance: Optional[float] = None, net_gex: Optional[float] = None) -> bool:
    """Send Telegram alert when Pivot Signal changes to BUY/SELL.

    Returns True when an alert was sent (or already sent for this signal),
    False when nothing was sent or delivery failed.
    """
    key = ticker.upper()
    if not signal:
        _last_alerts.pop(key, None)
        return False
    prev = _last_alerts.get(key)
    if prev == signal:
        return True
    spot_str = f"${spot:,.2f}" if isinstance(spot, (int, float)) else "N/A"
    support_str = f"${support:,.2f}" if isinstance(support, (int, float)) else "N/A"
    resistance_str = f"${resistance:,.2f}" if isinstance(resistance, (int, float)) else "N/A"
    net_gex_str = f"{net_gex:,.0f}" if isinstance(net_gex, (int, float)) else "N/A"
    emoji = "🟢" if signal == "BUY" else "🔴" if signal == "SELL" else ""
    text = f"{ticker} | {spot_str} | {signal} | {emoji} GEX: {net_gex_str} | Support: {support_str} | Resistance: {resistance_str}"
    if not _send_message(text):
        return False
    _last_alerts[key] = signal
    return True
