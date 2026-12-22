"""Telegram alerts: GEX wall-zone BUY signals + multi-timeframe BUY/SELL signals.

Every MTF_SCAN_INTERVAL_SECS (5 min) during market hours, one scan pass
over ticker_list evaluates two independent rule sets:

1. GEX wall-zone alerts (live spot vs. a GEX wall, zone width =
   strike spacing / 4, gated by 1m RSI):

   BUY CALL = put_wall  < spot < put_wall  + spacing/4  AND 1m RSI < 30
   BUY PUT  = put_wall  > spot > put_wall  - spacing/4  AND 1m RSI > 70
   BUY PUT  = call_wall > spot > call_wall - spacing/4  AND 1m RSI > 70
   BUY CALL = call_wall < spot < call_wall + spacing/4  AND 1m RSI < 30

2. Multi-timeframe signal alerts, via gold_trading_signal():

   BUY  = 4h close > EMA200  AND 15m ADX > 20 AND 15m RSI > 55
          AND 15m close breaks the prior 20-bar high
   SELL = 4h close < EMA200  AND 15m ADX > 20 AND 15m RSI < 45
          AND 15m close breaks the prior 20-bar low

Both rule sets are deduplicated per ticker and sent on a background worker
thread under separate "GEX Wall Alerts" and "MTF Signal Alerts" headers.
Wall-zone alerts recommend both BUY CALL and BUY PUT at the ATM strike;
MTF BUY alerts recommend BUY CALL at ``atm_strike + spacing`` and MTF SELL
alerts BUY PUT at ``atm_strike - spacing``.
"""

from datetime import datetime
import json
import logging
import threading
import time
import urllib.error
import urllib.request

import pandas as pd
import streamlit as st

from scripts._utils import extract_quote_last, is_market_open

from scripts import config
from scripts.walls import (
    MTF_BREAKOUT_BARS,
    MTF_LOAD_TIMEFRAMES,
    _data_symbol,
    _load_signal_frame,
    get_strike_increment,
    gold_trading_signal,
)
from scripts.option_streaming_service import (
    _get_stream_symbol,
    _index_option_root,
    _make_option_symbol,
    _normalize_display_symbol,
)
from scripts.calculations import get_strike_spacing, calculate_atm_strike

logger = logging.getLogger("gex.telegram_alerts")

# Telegram configuration check
TELEGRAM_CONFIGURED = bool(config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID)

# --- Multi-timeframe signal alerts -----------------------------------------
# The gold_trading_signal() logic lives in scripts.flow and is shared with the
# Order Flow grid's gold_trading_signal column.  Scans are throttled and run
# on a worker thread so candle refreshes never block Streamlit.
MTF_SCAN_INTERVAL_SECS = 300  # one scan every 5 minutes

# Dedup: last alerted signal per ticker.  A ticker re-alerts only after its
# signal goes flat (None).
_mtf_state_lock = threading.Lock()
_mtf_last_signal: dict[str, str] = {}
_mtf_scan_thread: threading.Thread | None = None
_mtf_last_scan_started = 0.0

# --- GEX wall-zone alerts ---------------------------------------------------
# Spot sitting within spacing/4 of a GEX wall, confirmed by the direction of
# the latest 15m candle.  State holds the last alerted signal ("BUY CALL" /
# "BUY PUT") per ticker so a live setup alerts once and re-alerts only after
# the condition goes inactive.
WALL_ALERT_HEADER = "GEX Wall Alerts"
WALL_ALERT_ZONE_FRACTION = 0.25  # zone width = strike spacing / 4
WALL_ALERT_RSI_TIMEFRAME = "1m"  # RSI gate timeframe for wall-zone alerts
WALL_ALERT_RSI_OVERBOUGHT = 70.0  # BUY PUT needs 1m RSI > 70
WALL_ALERT_RSI_OVERSOLD = 30.0    # BUY CALL needs 1m RSI < 30
_wall_state_lock = threading.Lock()
_wall_last_signal: dict[str, str] = {}


# ---------------------------------------------------------------------------
# Multi-timeframe (15m / 4h) signal alerts
# ---------------------------------------------------------------------------

def _mtf_state_get(symbol: str) -> str | None:
    with _mtf_state_lock:
        return _mtf_last_signal.get(symbol)


def _mtf_state_set(symbol: str, signal: str) -> None:
    with _mtf_state_lock:
        _mtf_last_signal[symbol] = signal


def _mtf_state_clear(symbol: str) -> None:
    with _mtf_state_lock:
        _mtf_last_signal.pop(symbol, None)


def _wall_state_get(symbol: str) -> str | None:
    with _wall_state_lock:
        return _wall_last_signal.get(symbol)


def _wall_state_set(symbol: str, signal: str) -> None:
    with _wall_state_lock:
        _wall_last_signal[symbol] = signal


def _wall_state_clear(symbol: str) -> None:
    with _wall_state_lock:
        _wall_last_signal.pop(symbol, None)


def _fetch_option_mark(
    display: str,
    option_type: str,
    strike: float,
    client,
    atm_svc,
) -> float | None:
    """REST mark for the option contract at *strike* on the front expiry.

    The MTF alert recommends an off-ATM contract (BUY CALL atm + spacing,
    BUY PUT atm - spacing), so the ATM mark in the snapshot is the wrong
    price.  Quote the target OCC symbol directly and return its mark;
    None when the symbol cannot be built or the quote is unavailable.
    """
    if client is None or atm_svc is None or strike <= 0:
        return None
    try:
        exp = atm_svc.get_ticker_expiration(display)
        if not exp:
            return None
        parts = exp.split("-")
        if len(parts) != 3:
            return None
        yymmdd = parts[0][2:] + parts[1] + parts[2]

        norm = _normalize_display_symbol(display)
        stream_sym = _get_stream_symbol(norm)
        if stream_sym != norm:
            root = _index_option_root(norm, exp)
            if not root:
                return None
        else:
            root = stream_sym

        occ = _make_option_symbol(root, yymmdd, option_type, strike)
        from scripts.walls import run_async
        from scripts.client import fetch_quotes

        resp = run_async(fetch_quotes(client, [occ]))
        if not isinstance(resp, dict):
            return None
        clean = occ.replace(" ", "")
        qd = resp.get(occ) or resp.get(clean) or {}
        qq = qd.get("quote") or qd.get(occ) or qd.get(clean) or qd
        if not isinstance(qq, dict):
            return None
        return extract_quote_last(qq, prefer_mark=True)
    except Exception:
        logger.debug(
            "MTF: shifted option mark fetch failed for %s %s %s",
            display, option_type, strike, exc_info=True,
        )
        return None


def _exp_part(expiration) -> str:
    """' | Exp: MM-DD' for a YYYY-MM-DD expiration, or '' when unavailable."""
    if not expiration:
        return ""
    try:
        exp_mmdd = datetime.strptime(
            str(expiration)[:10], "%Y-%m-%d"
        ).strftime("%m-%d")
        return f" | Exp: {exp_mmdd}"
    except (TypeError, ValueError):
        return ""


def _wall_context_str(put_wall, call_wall) -> str:
    """' | Support: X | Resistance: Y' for whichever walls are known."""
    wall_parts: list[str] = []
    if put_wall is not None:
        try:
            wall_parts.append(f"Support: {float(put_wall):g}")
        except (TypeError, ValueError):
            pass
    if call_wall is not None:
        try:
            wall_parts.append(f"Resistance: {float(call_wall):g}")
        except (TypeError, ValueError):
            pass
    return f" | {' | '.join(wall_parts)}" if wall_parts else ""


def _option_recommendation(
    display: str,
    signal: str,
    atm_strike: float | None,
    spacing: float,
    client,
    atm_svc,
    use_offset: bool = True,
) -> str:
    """Formatted option leg for *signal* ('BUY CALL' / 'BUY PUT').

    With *use_offset* (MTF alerts) BUY CALL targets ``atm_strike + spacing``
    on the call side and BUY PUT targets ``atm_strike - spacing`` on the put
    side.  Without it (wall-zone alerts) both target the ATM strike itself.
    The mark for that exact strike is quoted via REST and falls back to
    ``N/A``.
    """
    if atm_strike is None:
        return ""
    if signal == "BUY CALL":
        target_strike = atm_strike + spacing if use_offset else atm_strike
        option_type, option_label = "C", "BUY CALL"
    elif signal == "BUY PUT":
        target_strike = atm_strike - spacing if use_offset else atm_strike
        option_type, option_label = "P", "BUY PUT"
    else:
        return ""
    target_price = _fetch_option_mark(
        display, option_type, target_strike, client, atm_svc
    )
    if target_price is not None:
        return f" | {option_label} {target_strike:g} @ {float(target_price):.2f}"
    return f" | {option_label} {target_strike:g} @ N/A"


def _wall_zone_spacing(display: str, spot: float) -> float:
    """Strike spacing for the wall-zone width and ATM offsets.

    Uses the ticker's chain-derived strike increment when the wall refresh
    has seen the chain (same source as the grid's Spot-cell zone coloring),
    falling back to the price-bucket heuristic from ``get_strike_spacing``.
    """
    try:
        inc = get_strike_increment(display)
    except Exception:
        inc = None
    if inc:
        try:
            inc = float(inc)
            if inc > 0:
                return inc
        except (TypeError, ValueError):
            pass
    return get_strike_spacing(float(spot)) if spot > 0 else 0.0


def _wall_zone_signal(
    spot: float | None,
    put_wall: float | None,
    call_wall: float | None,
    spacing: float | None,
    rsi: float | None,
) -> tuple[bool, str | None]:
    """Evaluate the four GEX wall-zone BUY rules.

    Returns ``(evaluated, signal)``.  ``evaluated`` is False when inputs are
    missing (no spot yet, no wall data, no strike spacing, or no 1m RSI) so
    the caller can keep its dedup state and avoid re-alerting after a
    transient data gap.  ``signal`` is ``"BUY CALL"``, ``"BUY PUT"`` or None.

    Zone width is ``spacing / 4``; the 1m RSI gates direction:

    * put_wall  < spot < put_wall  + zone  and RSI < 30 -> BUY CALL
    * put_wall  > spot > put_wall  - zone  and RSI > 70 -> BUY PUT
    * call_wall > spot > call_wall - zone  and RSI > 70 -> BUY PUT
    * call_wall < spot < call_wall + zone  and RSI < 30 -> BUY CALL
    """
    if spot is None or pd.isna(spot) or spot <= 0:
        return False, None
    if spacing is None or spacing <= 0:
        return False, None
    if put_wall is None and call_wall is None:
        return False, None
    if rsi is None or pd.isna(rsi):
        return False, None
    try:
        spot_f = float(spot)
        rsi_f = float(rsi)
    except (TypeError, ValueError):
        return False, None
    zone = float(spacing) * WALL_ALERT_ZONE_FRACTION
    try:
        if put_wall is not None:
            pw = float(put_wall)
            if pw < spot_f < pw + zone:
                return True, (
                    "BUY CALL" if rsi_f < WALL_ALERT_RSI_OVERSOLD else None
                )
            if pw > spot_f > pw - zone:
                return True, (
                    "BUY PUT" if rsi_f > WALL_ALERT_RSI_OVERBOUGHT else None
                )
        if call_wall is not None:
            cw = float(call_wall)
            if cw > spot_f > cw - zone:
                return True, (
                    "BUY PUT" if rsi_f > WALL_ALERT_RSI_OVERBOUGHT else None
                )
            if cw < spot_f < cw + zone:
                return True, (
                    "BUY CALL" if rsi_f < WALL_ALERT_RSI_OVERSOLD else None
                )
    except (TypeError, ValueError):
        return False, None
    return True, None


def _format_wall_alert(
    display: str,
    signal: str,
    spot: float,
    put_wall: float | None,
    call_wall: float | None,
    atm_strike: float | None,
    spacing: float,
    expiration,
    client,
    atm_svc,
) -> str:
    """One formatted GEX wall-zone alert line."""
    emoji = "🟢" if signal == "BUY CALL" else "🔴"
    option_str = _option_recommendation(
        display, signal, atm_strike, spacing, client, atm_svc,
        use_offset=False,
    )
    wall_str = _wall_context_str(put_wall, call_wall)
    exp_part = _exp_part(expiration)
    return (
        f"{emoji} {display} | {float(spot):.2f}"
        f"{option_str}{exp_part}{wall_str}"
    )


def generate_telegram_alerts(
    tickers: list[str] | None = None,
    client=None,
    atm_svc=None,
) -> dict[str, list[str]]:
    """Evaluate both alert rule sets for every tracked ticker.

    Returns ``{"mtf": [...], "wall": [...]}`` with one formatted line per
    ticker whose signal is newly active.  Each rule set is deduplicated
    independently; a setup that stops matching clears its dedup state so a
    later re-trigger alerts again.

    *atm_svc* is the ATM option service used for the GEX / ATM-strike /
    wall context.  It must be passed in when this runs on the scan worker
    thread, because ``st.session_state`` is not available there.
    """
    result: dict[str, list[str]] = {"mtf": [], "wall": []}
    if not is_market_open():
        return result

    if tickers is None:
        try:
            tickers = list(st.session_state.get("ticker_list", []))
        except Exception:
            tickers = []
    if client is None:
        try:
            client = st.session_state.get("client")
        except Exception:
            client = None
    if atm_svc is None:
        try:
            atm_svc = st.session_state.get("atm_option_service")
        except Exception:
            atm_svc = None

    seen: set[str] = set()
    ordered: list[tuple[str, str]] = []  # (display symbol, cache/API symbol)
    for ticker in tickers:
        display = _normalize_display_symbol(ticker)
        if display and display not in seen:
            seen.add(display)
            ordered.append((display, _data_symbol(ticker)))

    for display, data_symbol in ordered:
        try:
            frames = {
                tf: _load_signal_frame(data_symbol, tf, client)
                for tf in MTF_LOAD_TIMEFRAMES
            }
            df_15m, df_4h = frames["15m"], frames["4h"]
            df_rsi = _load_signal_frame(
                data_symbol, WALL_ALERT_RSI_TIMEFRAME, client
            )
            df_1h = pd.DataFrame()  # signature compatibility; rule set unused

            # Context fields: net GEX, ATM strike/premium, and GEX walls.
            # The snapshot is read through the service passed in from the
            # Streamlit script thread (st.session_state is unavailable on
            # this worker thread).
            net_gex = None
            gex_emoji = "⚪"
            atm_strike = None
            expiration = None
            put_wall = None
            call_wall = None
            spot = 0.0
            if atm_svc is not None:
                snap = atm_svc.get_ticker_snapshot(display) or {}
                expiration = atm_svc.get_ticker_expiration(display)
                spot = snap.get("spot") or 0.0
                net_gex = snap.get("net_gex")
                put_wall = snap.get("put_wall")
                call_wall = snap.get("call_wall")
                if net_gex is not None:
                    if net_gex > 0:
                        gex_emoji = "🟢"
                    elif net_gex < 0:
                        gex_emoji = "🔴"
                    else:
                        gex_emoji = "⚪"

            # Fall back to the signal bar's close when the live snapshot has
            # no spot yet, so alerts still carry a spot/ATM strike.
            if not spot:
                for fallback_frame in (df_15m, df_rsi):
                    if fallback_frame.empty:
                        continue
                    try:
                        spot = float(fallback_frame.iloc[-1]["close"])
                    except (TypeError, ValueError, KeyError):
                        spot = 0.0
                    if spot:
                        break

            # --- GEX wall-zone alerts -------------------------------------
            # Live spot inside spacing/4 of a put/call wall, gated by the 1m
            # RSI (oversold < 30 for BUY CALL, overbought > 70 for BUY PUT).
            # Both BUY CALL and BUY PUT target the ATM strike at its own mark.
            wall_spacing = (
                _wall_zone_spacing(display, float(spot)) if spot > 0 else 0.0
            )
            wall_rsi = (
                df_rsi.iloc[-1].get("rsi") if not df_rsi.empty else None
            )
            wall_evaluated, wall_signal = _wall_zone_signal(
                spot=spot,
                put_wall=put_wall,
                call_wall=call_wall,
                spacing=wall_spacing,
                rsi=wall_rsi,
            )
            if not wall_evaluated:
                pass  # data gap: keep dedup state, never re-alert spuriously
            elif wall_signal is None:
                _wall_state_clear(display)
            elif _wall_state_get(display) != wall_signal:
                wall_atm = (
                    round(float(spot) / wall_spacing) * wall_spacing
                    if wall_spacing > 0 else None
                )
                wall_alert = _format_wall_alert(
                    display=display,
                    signal=wall_signal,
                    spot=float(spot),
                    put_wall=put_wall,
                    call_wall=call_wall,
                    atm_strike=wall_atm,
                    spacing=wall_spacing,
                    expiration=expiration,
                    client=client,
                    atm_svc=atm_svc,
                )
                result["wall"].append(wall_alert)
                _wall_state_set(display, wall_signal)
                logger.info("WALL TELEGRAM ALERT generated: %s", wall_alert)

            # --- Multi-timeframe signal alerts ----------------------------
            # Distinguish "no signal" from "could not evaluate": a transient
            # data gap must not clear the dedup state and trigger a duplicate
            # alert once the data comes back.
            if df_15m.empty or df_4h.empty or len(df_15m) < MTF_BREAKOUT_BARS + 2:
                continue
            last_15m = df_15m.iloc[-1]
            last_4h = df_4h.iloc[-1]
            if any(
                pd.isna(v)
                for v in (
                    last_15m.get("adx"),
                    last_15m.get("rsi"),
                    last_4h.get("ema_200"),
                    last_4h.get("close"),
                )
            ):
                continue

            signal = gold_trading_signal(df_15m, df_1h, df_4h)
            if signal is None:
                _mtf_state_clear(display)
                continue
            if _mtf_state_get(display) == signal:
                continue

            if spot > 0:
                try:
                    atm_strike = calculate_atm_strike(float(spot))
                except Exception:
                    atm_strike = None

            trend = "above" if float(last_4h["close"]) >= float(last_4h["ema_200"]) else "below"
            emoji = "🟢" if signal == "BUY" else "🔴"
            gex_part = ""
            if net_gex is not None:
                gex_part = f" | {gex_emoji} GEX: {net_gex:+,.0f}"
            option_str = ""
            if atm_strike is not None:
                spacing = get_strike_spacing(float(spot)) if spot > 0 else 0.0
                option_str = _option_recommendation(
                    display,
                    "BUY CALL" if signal == "BUY" else "BUY PUT",
                    atm_strike,
                    spacing,
                    client,
                    atm_svc,
                )
            wall_str = _wall_context_str(put_wall, call_wall)
            exp_part = _exp_part(expiration)
            alert = (
                f"{emoji} {display} | MTF {signal} | {float(last_15m['close']):.2f} | "
                f"ADX {float(last_15m['adx']):.1f} | RSI {float(last_15m['rsi']):.1f} | "
                f"4H {trend} EMA200{gex_part}{option_str}{wall_str}{exp_part}"
            )
            result["mtf"].append(alert)
            _mtf_state_set(display, signal)
            logger.info("MTF TELEGRAM ALERT generated: %s", alert)
        except Exception:
            logger.exception("Telegram signal evaluation failed for %s", display)

    return result


def generate_mtf_telegram_alerts(
    tickers: list[str] | None = None,
    client=None,
    atm_svc=None,
) -> list[str]:
    """MTF-only view of :func:`generate_telegram_alerts` (compat wrapper)."""
    return generate_telegram_alerts(
        tickers=tickers, client=client, atm_svc=atm_svc
    )["mtf"]


def _mtf_scan_worker(tickers: list[str], client, atm_svc=None) -> None:
    global _mtf_scan_thread
    try:
        alerts = generate_telegram_alerts(
            tickers=tickers, client=client, atm_svc=atm_svc
        )
        if alerts["mtf"]:
            send_mtf_alerts(alerts["mtf"])
        if alerts["wall"]:
            send_wall_zone_alerts(alerts["wall"])
    except Exception:
        logger.exception("MTF Telegram signal scan failed")
    finally:
        with _mtf_state_lock:
            _mtf_scan_thread = None


def maybe_send_mtf_alerts(
    tickers: list[str] | None = None,
    client=None,
    atm_svc=None,
) -> None:
    """Start a throttled background scan for the Telegram alert rules.

    Safe to call on every UI tick: it only launches one worker every
    ``MTF_SCAN_INTERVAL_SECS`` and never blocks the calling fragment.

    The worker evaluates the GEX wall-zone BUY CALL / BUY PUT rules and the
    multi-timeframe BUY/SELL signal, sending each under its own header.

    *atm_svc* should be supplied from the Streamlit script thread so the
    worker can read live spot, the ATM strike and the GEX walls for each
    alert.
    """
    global _mtf_scan_thread, _mtf_last_scan_started

    if not TELEGRAM_CONFIGURED or not is_market_open():
        return

    if atm_svc is None:
        try:
            atm_svc = st.session_state.get("atm_option_service")
        except Exception:
            atm_svc = None

    now = time.time()
    with _mtf_state_lock:
        if _mtf_scan_thread is not None and _mtf_scan_thread.is_alive():
            return
        if now - _mtf_last_scan_started < MTF_SCAN_INTERVAL_SECS:
            return
        _mtf_last_scan_started = now

    if tickers is None:
        try:
            tickers = list(st.session_state.get("ticker_list", []))
        except Exception:
            tickers = []
    if not tickers:
        try:
            from scripts.option_streaming_service import _load_ticker_list

            tickers = _load_ticker_list()
        except Exception:
            tickers = []
    if not tickers:
        return

    thread = threading.Thread(
        target=_mtf_scan_worker,
        args=(list(tickers), client, atm_svc),
        daemon=True,
        name="mtf-signal-scan",
    )
    with _mtf_state_lock:
        _mtf_scan_thread = thread
    thread.start()


def _send_telegram_message(title: str, alerts: list[str]) -> bool:
    """Join alert lines under *title* and POST them to Telegram."""
    if not TELEGRAM_CONFIGURED or not alerts:
        return False

    text = "\n".join(alerts)
    message = f"<b>{title}</b>\n\n{text}"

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


def _send_alerts_in_chunks(title: str, alerts: list[str]) -> bool:
    """Send *alerts* under *title* in chunks of 20 lines per message."""
    if not alerts:
        return False
    chunk_size = 20
    sent_any = False
    for start in range(0, len(alerts), chunk_size):
        sent_any = _send_telegram_message(
            title, alerts[start:start + chunk_size]
        ) or sent_any
    return sent_any


def send_mtf_alerts(alerts: list[str]) -> bool:
    """Send multi-timeframe BUY/SELL alerts to Telegram.

    Signals are chunked so a large watchlist can never exceed Telegram's
    4,096-character message limit.
    """
    return _send_alerts_in_chunks("MTF Signal Alerts", alerts)


def send_wall_zone_alerts(alerts: list[str]) -> bool:
    """Send GEX wall-zone BUY CALL / BUY PUT alerts to Telegram."""
    return _send_alerts_in_chunks(WALL_ALERT_HEADER, alerts)
