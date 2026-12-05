"""Telegram alerts for GEX Wall-based BUY signals.

Generates alerts ONLY for two specific BUY conditions:

1. BUY CALL: Spot price is below the stable GEX Put Wall upper threshold.
    Condition: Spot_Price < Put_Wall + (Strike_Spacing / 4)
    - Put Wall must be confirmed STABLE based on GEX wall stability metrics.

2. BUY PUT: Spot price is above the stable GEX Call Wall lower threshold.
    Condition: Spot_Price > Call_Wall - (Strike_Spacing / 4)
    - Call Wall must be confirmed STABLE based on GEX wall stability metrics.

 STRICT RULES:
- Alert ONLY when the respective wall is STABLE and the exact price condition is satisfied.
- Ignore unstable walls, price outside the specified ranges, and incomplete data.
- Do NOT generate SELL, HOLD, WAIT, neutral, or speculative alerts.
- Avoid duplicate alerts for the same stock and signal while the condition remains active.
- Re-alert only after the condition becomes inactive and triggers again.
- Monitor all symbols independently.
- Use real-time spot prices and the latest available GEX data.
- Do not assume a wall is stable without sufficient confirmation.

OUTPUT FORMAT:
Only output qualifying alerts, with a maximum of 5 lines per update.

Example:
AAPL | Spot: 250.25 | BUY CALL @ 45.25 | Put Wall: 250.00 | Exp: 2024-12-20
TSLA | Spot: 345.50 | BUY PUT @ 345.50 | Call Wall: 346.00 | Exp: 2024-12-20

If no qualifying signals exist, output NOTHING. Do not provide explanations,
summaries, market commentary, or additional text.

ALERT DELIVERY:
Alerts are only sent during US market hours (09:30-16:00 ET, Mon-Fri).
This prevents noise from after-hours and weekend alerts.
"""

import json
import logging
import time
import urllib.error
import urllib.request

import streamlit as st

from scripts._utils import is_market_open

from scripts import config
from scripts.option_streaming_service import _normalize_display_symbol
from scripts.calculations import get_strike_spacing

logger = logging.getLogger("gex.telegram_alerts")

# Telegram configuration check
TELEGRAM_CONFIGURED = bool(config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID)

def _wall_is_stable(display_key: str, side: str) -> bool:
    """Check if a GEX wall is confirmed STABLE.

    Delegates to the single source of truth in flow.py, which tracks
    stability per ticker in its module-level _wall_stability dict
    (an unchanged wall surviving _WALL_STABLE_REFRESHES refreshes).
    """
    from scripts import flow

    return flow._wall_is_stable(display_key, side)

# Per-ticker alert state tracking - use session state to persist
# Format: {symbol: {"call": last_alert_ts, "put": last_alert_ts}}


def _get_alert_state() -> dict:
    """Get or create the alert state from session state."""
    s = st.session_state
    if "_alert_state" not in s:
        s["_alert_state"] = {}
    return s["_alert_state"]


def _get_kronos_forecasts_cache() -> dict:
    """Get or create the Kronos forecasts cache from session state."""
    s = st.session_state
    print(f"DEBUG: _get_kronos_forecasts_cache called", flush=True)
    cache_key = 'kronos_forecasts_cache'
    print(f"DEBUG: '{cache_key}' in s: {cache_key in s}", flush=True)
    if cache_key not in s:
        print(f"DEBUG: Initializing {cache_key}", flush=True)
        s[cache_key] = {}
    return s[cache_key]


def _is_alert_needed(symbol: str, signal_type: str) -> bool:
    """True when this ticker+signal has no live alert yet.

    Dedup is per (ticker, signal type).  The caller clears the timestamp
    whenever the full condition goes inactive, so once the condition
    re-triggers the signal alerts again.

    Signal types: "call" (BUY CALL), "put" (BUY PUT)
    """
    state = _get_alert_state()
    state_symbol = state.setdefault(symbol, {"call": None, "put": None})
    return state_symbol[signal_type] is None


def _update_alert_timestamp(symbol: str, signal_type: str) -> None:
    """Update the last alert timestamp for a signal."""
    state = _get_alert_state()
    state_symbol = state.setdefault(symbol, {"call": None, "put": None})
    state_symbol[signal_type] = time.time()


def _clear_alert_timestamp(symbol: str, signal_type: str) -> None:
    """Clear the dedup timestamp so the signal can alert again after the
    condition goes inactive (re-alert on reactivation)."""
    state = _get_alert_state()
    state_symbol = state.setdefault(symbol, {"call": None, "put": None})
    state_symbol[signal_type] = None


def generate_telegram_alerts() -> list[str]:
    """Generate Telegram alerts for qualifying BUY signals.

    Returns a list of alert strings (max 5) for symbols that meet the criteria.
    Only sends alerts during US market hours (09:30-16:00 ET, Mon-Fri).
    """
    print("DEBUG: generate_telegram_alerts called!", flush=True)
    # Only generate alerts during market hours
    if not is_market_open():
        print("DEBUG: Market not open, skipping alerts", flush=True)
        return []

    alerts: list[str] = []
    s = st.session_state

    # Get the current symbol and all tracked tickers
    current_sym = _normalize_display_symbol(s.get("symbol", ""))
    tickers = list(s.get("ticker_history", []))

    # If current symbol is not in ticker history, add it
    if current_sym and current_sym not in tickers:
        tickers = [current_sym] + tickers

    for ticker in tickers:
        print(f"DEBUG: Processing ticker: {ticker}", flush=True)
        if len(alerts) >= 5:
            break

        t_upper = _normalize_display_symbol(ticker)
        print(f"DEBUG: Normalized ticker: {t_upper}", flush=True)

        # Get Kronos forecast - use normalized ticker as cache key
        kronos_forecasts = _get_kronos_forecasts_cache()
        print(f"DEBUG: Ticker {t_upper}, forecasts_cache has {len(kronos_forecasts)} entries", flush=True)
        print(f"DEBUG: Cache keys: {list(kronos_forecasts.keys())}", flush=True)

        kronos_forecast = None
        if t_upper in kronos_forecasts:
            print(f"DEBUG: Ticker {t_upper} found in cache", flush=True)
            forecast_data = kronos_forecasts[t_upper].get("forecast_df")
            print(f"DEBUG: forecast_df is {forecast_data}, type: {type(forecast_data)}", flush=True)

            if forecast_data is not None and len(forecast_data) > 0:
                pred_values = forecast_data[['close']].to_numpy().reshape(1, -1)
                if pred_values.size > 0:
                    kronos_forecast = pred_values[0, -1]
                    print(f"DEBUG: Kronos forecast extracted: {kronos_forecast}", flush=True)

        # Format Kronos forecast if available
        kronos_str = ""
        if kronos_forecast is not None:
            kronos_str = " | Kronos: $" + kronos_forecast.toFixed(2)
            print(f"DEBUG: Kronos string: {kronos_str}", flush=True)
        else:
            print(f"DEBUG: No Kronos forecast available", flush=True)

        # Get current data
        atm_svc = s.get("atm_option_service")
        if not atm_svc:
            continue

        snap = atm_svc.get_ticker_snapshot(t_upper)
        if not snap:
            continue

        spot = snap.get("spot", 0.0)
        put_wall = snap.get("put_wall")
        call_wall = snap.get("call_wall")
        wall_prices = snap.get("wall_prices", {})
        net_gex = snap.get("net_gex")
        # The snapshot has no expiration field; ask the service directly.
        expiration = atm_svc.get_ticker_expiration(t_upper)

        # Skip if missing critical data
        if spot <= 0:
            continue

        # Format expiration date for display
        exp_date = ""
        if expiration:
            # expiration is typically in format "YYYY-MM-DD" or similar
            exp_date = expiration

        spacing = get_strike_spacing(spot) if spot > 0 else 1.0
        zone = spacing * 0.25

        # Format NET GEX as plain text. Telegram's HTML parse_mode does NOT
        # support <span> or inline color styles — sending them makes the API
        # reject the whole message with HTTP 400 ("can't parse entities: Tag
        # span ..."). Use a colored emoji + explicit sign to convey direction.
        if net_gex is not None:
            if net_gex > 0:
                _gex_emoji = "🟢"
            elif net_gex < 0:
                _gex_emoji = "🔴"
            else:
                _gex_emoji = "⚪"
            gex_str = f"{_gex_emoji} GEX: {net_gex:+,.0f}"
        else:
            gex_str = "GEX: N/A"

        # BUY CALL requires ALL of:
        #   - Spot < Put_Wall + (Strike_Spacing / 4)
        #   - Put Wall STABLE
        #   - net GEX > 0
        print(f"DEBUG: Checking CALL condition - spot: {spot}, put_wall: {put_wall}, net_gex: {net_gex}", flush=True)
        _call_ok = (
            put_wall is not None
            and spot < put_wall + zone
            and _wall_is_stable(t_upper, "put")
            and net_gex is not None and net_gex > 0
        )
        print(f"DEBUG: _call_ok = {_call_ok}", flush=True)
        if _call_ok:
            print(f"DEBUG: Inside _call_ok block, checking _is_alert_needed", flush=True)
            if _is_alert_needed(t_upper, "call"):
                # CALL mark at put_wall + spacing strike
                target_strike_call = put_wall + spacing
                # Get CALL price at the target strike (put_wall + spacing)
                call_price = wall_prices.get("put_wall_plus_spacing_call_price")
                call_str = f"{float(call_price):.2f}" if call_price is not None else "N/A"

                # Get Kronos forecast for this ticker
                kronos_forecasts = _get_kronos_forecasts_cache()
                print(f"DEBUG: Ticker {t_upper}, forecasts_cache has {len(kronos_forecasts)} entries", flush=True)

                kronos_forecast = None
                if t_upper in kronos_forecasts:
                    print(f"DEBUG: Ticker {t_upper} found in cache", flush=True)
                    forecast_data = kronos_forecasts[t_upper].get("forecast_df")
                    print(f"DEBUG: forecast_df is {forecast_data}, type: {type(forecast_data)}", flush=True)

                    if forecast_data is not None and len(forecast_data) > 0:
                        pred_values = forecast_data[['close']].to_numpy().reshape(1, -1)
                        if pred_values.size > 0:
                            kronos_forecast = pred_values[0, -1]
                            print(f"DEBUG: Kronos forecast extracted: {kronos_forecast}", flush=True)

                # Format Kronos forecast if available
                kronos_str = ""
                if kronos_forecast is not None:
                    kronos_str = " | Kronos: $" + kronos_forecast.toFixed(2)
                    print(f"DEBUG: Kronos string: {kronos_str}", flush=True)
                else:
                    print(f"DEBUG: No Kronos forecast available", flush=True)

                alert = f"{gex_str} | {t_upper} | {spot:.2f} | BUY CALL {target_strike_call:.2f} @ {call_str}{kronos_str} | Exp: {exp_date}"
                alerts.append(alert)
                _update_alert_timestamp(t_upper, "call")
                logger.info(f"TELEGRAM ALERT generated: {alert}")
                if len(alerts) >= 5:
                    break
        else:
            # Condition inactive -> clear dedup so a later re-trigger re-alerts.
            _clear_alert_timestamp(t_upper, "call")

        # BUY PUT requires ALL of:
        #   - Spot > Call_Wall - (Strike_Spacing / 4)
        #   - Call Wall STABLE
        #   - net GEX < 0
        _put_ok = (
            call_wall is not None
            and spot > call_wall - zone
            and _wall_is_stable(t_upper, "call")
            and net_gex is not None and net_gex < 0
        )
        if _put_ok:
            if _is_alert_needed(t_upper, "put"):
                # PUT mark at call_wall - spacing strike
                target_strike_put = call_wall - spacing
                # Get PUT price at the target strike (call_wall - spacing)
                put_price = wall_prices.get("call_wall_minus_spacing_put_price")
                put_str = f"{float(put_price):.2f}" if put_price is not None else "N/A"

                # Get Kronos forecast for this ticker
                kronos_forecasts = _get_kronos_forecasts_cache()
                print(f"DEBUG: Ticker {t_upper} (PUT section), forecasts_cache has {len(kronos_forecasts)} entries", flush=True)

                kronos_forecast = None
                if t_upper in kronos_forecasts:
                    print(f"DEBUG: Ticker {t_upper} found in cache (PUT section)", flush=True)
                    forecast_data = kronos_forecasts[t_upper].get("forecast_df")
                    print(f"DEBUG: forecast_df is {forecast_data}, type: {type(forecast_data)}", flush=True)

                    if forecast_data is not None and len(forecast_data) > 0:
                        pred_values = forecast_data[['close']].to_numpy().reshape(1, -1)
                        if pred_values.size > 0:
                            kronos_forecast = pred_values[0, -1]
                            print(f"DEBUG: Kronos forecast extracted: {kronos_forecast}", flush=True)

                # Format Kronos forecast if available
                kronos_str = ""
                if kronos_forecast is not None:
                    kronos_str = " | Kronos: $" + kronos_forecast.toFixed(2)
                    print(f"DEBUG: Kronos string: {kronos_str}", flush=True)
                else:
                    print(f"DEBUG: No Kronos forecast available", flush=True)

                alert = f"{gex_str} | {t_upper} | {spot:.2f} | BUY PUT {target_strike_put:.2f} @ {put_str}{kronos_str} | Exp: {exp_date}"
                alerts.append(alert)
                _update_alert_timestamp(t_upper, "put")
                logger.info(f"TELEGRAM ALERT generated: {alert}")
                if len(alerts) >= 5:
                    break
        else:
            # Condition inactive -> clear dedup so a later re-trigger re-alerts.
            _clear_alert_timestamp(t_upper, "put")

    return alerts


def send_telegram_alerts(alerts: list[str]) -> bool:
    """Send alerts to Telegram if configured.

    Returns True if alerts were sent successfully, False otherwise.
    If Telegram is not configured, returns False without sending.
    """
    if not TELEGRAM_CONFIGURED or not alerts:
        return False

    text = "\n".join(alerts[:5])
    message = f"<b>GEX Alerts</b>\n\n{text}"

    url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": config.TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML"
    }

    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as response:
            if response.status == 200:
                logger.info(f"Telegram alerts sent: {len(alerts)} alert(s)")
                return True
            else:
                logger.error(f"Telegram API returned status {response.status}")
                return False
    except urllib.error.HTTPError as e:
        # HTTPError is a URLError subclass; read the response body so the
        # Telegram description (e.g. bad markup) is visible in the log.
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        logger.error(f"Failed to send Telegram alert: {e} {body}".strip())
        return False
    except urllib.error.URLError as e:
        logger.error(f"Failed to send Telegram alert: {e}")
        return False
    except Exception as e:
        logger.error(f"Failed to send Telegram alert: {e}")
        return False
