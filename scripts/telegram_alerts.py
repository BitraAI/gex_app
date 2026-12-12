"""Telegram alerts: GEX Wall BUY signals + multi-timeframe BUY/SELL signals.

Part 1 — GEX Wall alerts. Generates alerts ONLY for two specific BUY
conditions:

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

Part 2 — Multi-timeframe signals. Every MTF_SCAN_INTERVAL_SECS (5 min) during
market hours, gold_trading_signal() scans every ticker in ticker_list for:

  BUY  = 4h close > EMA200  AND 15m ADX > 20 AND 15m RSI > 55
         AND 15m close breaks the prior 20-bar high
  SELL = 4h close < EMA200  AND 15m ADX > 20 AND 15m RSI < 45
         AND 15m close breaks the prior 20-bar low

Signals are deduplicated per ticker and sent under a separate
"MTF Signal Alerts" header on a background worker thread.
"""

import json
import logging
import threading
import time
import urllib.error
import urllib.request

import pandas as pd
import pandas_ta_classic as ta
import streamlit as st

from scripts._utils import is_market_open

from scripts import config
from scripts.option_streaming_service import _normalize_display_symbol
from scripts.calculations import get_strike_spacing

logger = logging.getLogger("gex.telegram_alerts")

# Telegram configuration check
TELEGRAM_CONFIGURED = bool(config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID)

# --- Multi-timeframe signal alerts -----------------------------------------
# The gold_trading_signal() logic below runs on 15m momentum (ADX + RSI),
# 4h trend (close vs EMA 200) and a 20-bar 15m breakout.  Scans are throttled
# and run on a worker thread so candle refreshes never block Streamlit.
# The current rule set does not use df_1h, so only the two frames that feed
# the signal are loaded; the 1h argument remains in the signature for future
# rules without paying a candle-refresh cost on every scan.
MTF_LOAD_TIMEFRAMES = ("15m", "4h")
# Only compute the indicators each timeframe's rule actually reads: ADX is
# the most expensive pandas_ta call, so the 4h/daily frames skip it and the
# 15m frame skips EMA(200).
MTF_FRAME_INDICATORS = {
    "15m": ("rsi", "adx"),
    "4h": ("ema_200",),
    "1D": ("ema_200",),
}
MTF_SCAN_INTERVAL_SECS = 300  # one scan every 5 minutes
MTF_ADX_LENGTH = 14
MTF_RSI_LENGTH = 14
MTF_EMA_LENGTH = 200
MTF_BREAKOUT_BARS = 20

# Dedup: last alerted signal per ticker.  A ticker re-alerts only after its
# signal goes flat (None), matching the GEX alert behaviour.
_mtf_state_lock = threading.Lock()
_mtf_last_signal: dict[str, str] = {}
_mtf_scan_thread: threading.Thread | None = None
_mtf_last_scan_started = 0.0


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
    cache_key = 'kronos_forecasts_cache'
    if cache_key not in s:
        s[cache_key] = {}
    return s[cache_key]


def _kronos_forecast_suffix(ticker: str) -> str:
    """Return the ' | Kronos: $X.XX' alert suffix, or '' when unavailable."""
    entry = _get_kronos_forecasts_cache().get(ticker)
    if not entry:
        return ""
    forecast_data = entry.get("forecast_df")
    if forecast_data is None or len(forecast_data) == 0:
        return ""
    pred_values = forecast_data[["close"]].to_numpy().reshape(1, -1)
    if pred_values.size == 0:
        return ""
    return f" | Kronos: ${float(pred_values[0, -1]):.2f}"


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


def clear_alert_timestamps(symbol: str) -> None:
    """Clear both CALL and PUT dedup timestamps for one symbol.

    Called by the flow grid when a ticker leaves its GEX wall zone, so a
    later re-entry alerts again even though the alert scan only runs for
    tickers whose Kronos forecast was just refreshed.
    """
    _clear_alert_timestamp(symbol, "call")
    _clear_alert_timestamp(symbol, "put")


# ---------------------------------------------------------------------------
# Multi-timeframe (15m / 1h / 4h) gold-style signal alerts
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


def _prepare_signal_frame(
    df: pd.DataFrame | None,
    indicators: tuple[str, ...] = ("ema_200", "rsi", "adx"),
) -> pd.DataFrame:
    """Add the indicator columns required by :func:`gold_trading_signal`.

    Columns are named exactly like the Candlesticks tab
    (``ema_200``, ``rsi``, ``adx``) so the Telegram signal and the chart use
    the same formulas.  *indicators* limits the computation to the columns a
    caller actually reads.
    """
    if df is None or df.empty or "close" not in df.columns:
        return pd.DataFrame()

    out = df
    if "datetime" in out.columns:
        out = out.sort_values("datetime")
    # reset_index(drop=True) already returns a new frame, so the source cache
    # frame is never mutated.
    out = out.reset_index(drop=True)
    for col in ("open", "high", "low", "close", "volume"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce")

    close = out["close"]
    if "ema_200" in indicators:
        out["ema_200"] = ta.ema(close, length=MTF_EMA_LENGTH)
    if "rsi" in indicators:
        out["rsi"] = ta.rsi(close, length=MTF_RSI_LENGTH)

    if "adx" in indicators and all(col in out.columns for col in ("high", "low", "close")):
        adx_df = ta.adx(
            high=out["high"],
            low=out["low"],
            close=out["close"],
            length=MTF_ADX_LENGTH,
        )
        if adx_df is not None and not adx_df.empty:
            adx_col = f"ADX_{MTF_ADX_LENGTH}"
            if adx_col not in adx_df.columns:
                adx_col = adx_df.columns[0]
            out["adx"] = adx_df[adx_col].to_numpy()

    return out


def gold_trading_signal(
    df_15m: pd.DataFrame,
    df_1h: pd.DataFrame,
    df_4h: pd.DataFrame,
) -> str | None:
    """Multi-timeframe BUY/SELL signal (verbatim logic from the user).

    * 4h close vs EMA 200 sets the higher-timeframe trend.
    * 15m ADX > 20 plus RSI > 55 / < 45 confirms momentum.
    * 15m close breaking the prior 20-bar high/low confirms entry.

    Returns ``"BUY"``, ``"SELL"`` or ``None``.  ``df_1h`` is accepted for
    signature compatibility; the current rule set does not use it.
    """
    try:
        if df_15m is None or df_15m.empty or df_4h is None or df_4h.empty:
            return None
        if len(df_15m) < MTF_BREAKOUT_BARS + 2:
            return None

        last_15m = df_15m.iloc[-1]
        last_4h = df_4h.iloc[-1]

        adx = last_15m.get("adx")
        rsi = last_15m.get("rsi")
        ema_200 = last_4h.get("ema_200")
        close_4h = last_4h.get("close")
        if any(v is None or pd.isna(v) for v in (adx, rsi, ema_200, close_4h)):
            return None

        # 1. Higher timeframe trend
        bullish_trend = close_4h > ema_200
        bearish_trend = close_4h < ema_200

        # 2. Momentum confirmation
        bullish_momentum = adx > 20 and rsi > 55
        bearish_momentum = adx > 20 and rsi < 45

        # 3. Breakout detection (prior 20 bars, excluding the current one)
        prior_high = (
            df_15m["high"].shift(1).rolling(MTF_BREAKOUT_BARS).max().iloc[-1]
        )
        prior_low = (
            df_15m["low"].shift(1).rolling(MTF_BREAKOUT_BARS).min().iloc[-1]
        )
        close_15m = last_15m["close"]
        breakout_high = not pd.isna(prior_high) and close_15m > prior_high
        breakout_low = not pd.isna(prior_low) and close_15m < prior_low

        # 4. Signal generation
        if bullish_trend and bullish_momentum and breakout_high:
            return "BUY"
        if bearish_trend and bearish_momentum and breakout_low:
            return "SELL"
        return None
    except Exception:
        logger.debug("gold_trading_signal evaluation failed", exc_info=True)
        return None


def _data_symbol(ticker: str) -> str:
    """Symbol form used by the candle cache / Schwab price history.

    Index tickers are cached under their ``$`` form (``$SPX``, ``$RUT``,
    ``$NDX``); the display/dedup key is the normalized form (``SPX``).
    """
    canonical = _normalize_display_symbol(ticker)
    try:
        from scripts._constants import INDEX_SYMBOLS

        if canonical in INDEX_SYMBOLS:
            return f"${canonical}"
    except Exception:
        pass
    return canonical


def _load_cached_candles(symbol: str, timeframe: str) -> pd.DataFrame:
    """Read the Parquet cache, trying the ``$``/non-``$`` alias forms."""
    from scripts.client import load_candle_cache

    df = load_candle_cache(symbol, timeframe)
    if not df.empty:
        return df
    canonical = symbol.lstrip("$")
    for alias in (canonical, f"${canonical}"):
        if alias == symbol:
            continue
        df = load_candle_cache(alias, timeframe)
        if not df.empty:
            return df
    return df


def _frame_is_stale(df: pd.DataFrame | None, timeframe: str) -> bool:
    """True when the cache's last bar is older than roughly one timeframe."""
    if df is None or df.empty or "datetime" not in df.columns:
        return True
    try:
        last_ms = int(pd.to_numeric(df["datetime"], errors="coerce").dropna().iloc[-1])
        age = (pd.Timestamp.now(tz="UTC") - pd.Timestamp(last_ms, unit="ms", tz="UTC")).total_seconds()
    except Exception:
        return True

    from scripts.client import TIMEFRAMES

    tf_minutes = (TIMEFRAMES.get(timeframe) or {}).get("minutes")
    if tf_minutes is None:
        threshold = 600
    else:
        threshold = max(300, tf_minutes * 60)
    return age > threshold


def _load_signal_frame(
    symbol: str,
    timeframe: str,
    client=None,
) -> pd.DataFrame:
    """Load + refresh one timeframe and attach the signal indicators.

    Reads the shared Parquet cache first.  When the cache is stale (or
    empty) and a live client is available, ``fetch_candles_smart`` refreshes
    it through the same path the Candlesticks tab uses.
    """
    df = _load_cached_candles(symbol, timeframe)
    if (df.empty or _frame_is_stale(df, timeframe)) and client is not None:
        try:
            from scripts.flow import run_async
            from scripts.client import fetch_candles_smart

            df = run_async(fetch_candles_smart(client, symbol, timeframe))
        except Exception:
            logger.exception("MTF scan: candle refresh failed for %s %s", symbol, timeframe)

    frame = _prepare_signal_frame(
        df, MTF_FRAME_INDICATORS.get(timeframe, ("ema_200", "rsi", "adx"))
    )

    # The 1h/4h frames follow the app's shared TIMEFRAMES schema (backed by
    # Schwab 15m/30m bars), so the signal lines up with the Candlesticks tab.
    # If a cache still has fewer than ~200 bars for EMA(200), fall back to
    # the daily EMA(200) as the higher-timeframe trend filter. The daily
    # cache is read lazily only when this fallback is actually needed.
    if timeframe == "4h" and not frame.empty and pd.isna(frame["ema_200"].iloc[-1]):
        daily_frame = _prepare_signal_frame(
            _load_cached_candles(symbol, "1D"), MTF_FRAME_INDICATORS["1D"]
        )
        if not daily_frame.empty:
            daily_ema = daily_frame["ema_200"].iloc[-1] if "ema_200" in daily_frame else None
            if daily_ema is not None and not pd.isna(daily_ema):
                frame["ema_200"] = float(daily_ema)
    return frame


def generate_mtf_telegram_alerts(
    tickers: list[str] | None = None,
    client=None,
) -> list[str]:
    """Evaluate the multi-timeframe signal for every tracked ticker.

    Returns one formatted alert per ticker whose signal changed and is
    currently BUY/SELL.  Alerts are suppressed while the same signal
    remains active; a flat (None) signal clears the dedup so a later
    re-trigger alerts again.
    """
    if not is_market_open():
        return []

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

    seen: set[str] = set()
    ordered: list[tuple[str, str]] = []  # (display symbol, cache/API symbol)
    for ticker in tickers:
        display = _normalize_display_symbol(ticker)
        if display and display not in seen:
            seen.add(display)
            ordered.append((display, _data_symbol(ticker)))

    alerts: list[str] = []
    for display, data_symbol in ordered:
        try:
            frames = {
                tf: _load_signal_frame(data_symbol, tf, client)
                for tf in MTF_LOAD_TIMEFRAMES
            }
            df_15m, df_4h = frames["15m"], frames["4h"]
            df_1h = pd.DataFrame()  # signature compatibility; rule set unused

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

            trend = "above" if float(last_4h["close"]) >= float(last_4h["ema_200"]) else "below"
            emoji = "🟢" if signal == "BUY" else "🔴"
            alert = (
                f"{emoji} {display} | MTF {signal} | {float(last_15m['close']):.2f} | "
                f"ADX {float(last_15m['adx']):.1f} | RSI {float(last_15m['rsi']):.1f} | "
                f"4H {trend} EMA200"
            )
            alerts.append(alert)
            _mtf_state_set(display, signal)
            logger.info("MTF TELEGRAM ALERT generated: %s", alert)
        except Exception:
            logger.exception("MTF signal evaluation failed for %s", display)

    return alerts


def _mtf_scan_worker(tickers: list[str], client) -> None:
    global _mtf_scan_thread
    try:
        alerts = generate_mtf_telegram_alerts(tickers=tickers, client=client)
        if alerts:
            send_mtf_alerts(alerts)
    except Exception:
        logger.exception("MTF Telegram signal scan failed")
    finally:
        with _mtf_state_lock:
            _mtf_scan_thread = None


def maybe_send_mtf_alerts(tickers: list[str] | None = None, client=None) -> None:
    """Start a throttled background scan for the multi-timeframe signal.

    Safe to call on every UI tick: it only launches one worker every
    ``MTF_SCAN_INTERVAL_SECS`` and never blocks the calling fragment.
    """
    global _mtf_scan_thread, _mtf_last_scan_started

    if not TELEGRAM_CONFIGURED or not is_market_open():
        return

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
        args=(list(tickers), client),
        daemon=True,
        name="mtf-signal-scan",
    )
    with _mtf_state_lock:
        _mtf_scan_thread = thread
    thread.start()


def generate_telegram_alerts(tickers: list[str] | None = None) -> list[str]:
    """Generate Telegram alerts for qualifying BUY signals.

    Args:
        tickers: Optional display symbols to scan. When omitted, every tracked
            ticker (plus the currently selected symbol) is scanned. The flow
            grid passes only the tickers whose Kronos forecast was just
            refreshed by the GEX-zone trigger.

    Returns a list of alert strings (max 5) for symbols that meet the criteria.
    Only sends alerts during US market hours (09:30-16:00 ET, Mon-Fri).
    """
    # Only generate alerts during market hours
    if not is_market_open():
        return []

    alerts: list[str] = []
    s = st.session_state

    if tickers is None:
        # Get the current symbol and all tracked tickers
        current_sym = _normalize_display_symbol(s.get("symbol", ""))
        tickers = list(s.get("ticker_list", []))

        # If current symbol is not in ticker history, add it
        if current_sym and current_sym not in tickers:
            tickers = [current_sym] + tickers
    else:
        # Normalize and dedupe the explicit list, preserving order.
        seen: set[str] = set()
        normalized: list[str] = []
        for ticker in tickers:
            t_upper = _normalize_display_symbol(ticker)
            if t_upper and t_upper not in seen:
                seen.add(t_upper)
                normalized.append(t_upper)
        tickers = normalized

    for ticker in tickers:
        if len(alerts) >= 5:
            break

        t_upper = _normalize_display_symbol(ticker)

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
        _call_ok = (
            put_wall is not None
            and spot < put_wall + zone
            and _wall_is_stable(t_upper, "put")
            and net_gex is not None and net_gex > 0
        )
        if _call_ok:
            if _is_alert_needed(t_upper, "call"):
                # CALL mark at put_wall + spacing strike
                target_strike_call = put_wall + spacing
                # Get CALL price at the target strike (put_wall + spacing)
                call_price = wall_prices.get("put_wall_plus_spacing_call_price")
                call_str = f"{float(call_price):.2f}" if call_price is not None else "N/A"
                kronos_str = _kronos_forecast_suffix(t_upper)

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
                kronos_str = _kronos_forecast_suffix(t_upper)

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


def send_telegram_alerts(alerts: list[str]) -> bool:
    """Send GEX-wall alerts to Telegram if configured (max 5 lines)."""
    return _send_telegram_message("GEX Alerts", alerts[:5])


def send_mtf_alerts(alerts: list[str]) -> bool:
    """Send multi-timeframe BUY/SELL alerts to Telegram.

    Signals are chunked so a large watchlist can never exceed Telegram's
    4,096-character message limit.
    """
    if not alerts:
        return False
    chunk_size = 20
    sent_any = False
    for start in range(0, len(alerts), chunk_size):
        sent_any = _send_telegram_message(
            "MTF Signal Alerts", alerts[start:start + chunk_size]
        ) or sent_any
    return sent_any
