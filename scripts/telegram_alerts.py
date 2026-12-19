"""Telegram alerts: multi-timeframe BUY/SELL signals.

Every MTF_SCAN_INTERVAL_SECS (5 min) during market hours,
gold_trading_signal() scans every ticker in ticker_list for:

  BUY  = 4h close > EMA200  AND 15m ADX > 20 AND 15m RSI > 55
         AND 15m close breaks the prior 20-bar high
  SELL = 4h close < EMA200  AND 15m ADX > 20 AND 15m RSI < 45
         AND 15m close breaks the prior 20-bar low

Signals are deduplicated per ticker and sent under the
"MTF Signal Alerts" header on a background worker thread.  BUY alerts
recommend BUY CALL at ``atm_strike + spacing`` and SELL alerts recommend
BUY PUT at ``atm_strike - spacing``.
"""

from datetime import datetime
import json
import logging
import threading
import time
import urllib.error
import urllib.request

import pandas as pd
import pandas_ta_classic as ta
import streamlit as st

from scripts._utils import extract_quote_last, is_market_open

from scripts import config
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
}
MTF_SCAN_INTERVAL_SECS = 300  # one scan every 5 minutes
MTF_ADX_LENGTH = 14
MTF_RSI_LENGTH = 14
MTF_EMA_LENGTH = 200
MTF_BREAKOUT_BARS = 20

# Dedup: last alerted signal per ticker.  A ticker re-alerts only after its
# signal goes flat (None).
_mtf_state_lock = threading.Lock()
_mtf_last_signal: dict[str, str] = {}
_mtf_scan_thread: threading.Thread | None = None
_mtf_last_scan_started = 0.0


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
        from scripts.flow import run_async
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


def generate_mtf_telegram_alerts(
    tickers: list[str] | None = None,
    client=None,
    atm_svc=None,
) -> list[str]:
    """Evaluate the multi-timeframe signal for every tracked ticker.

    Returns one formatted alert per ticker whose signal changed and is
    currently BUY/SELL.  Alerts are suppressed while the same signal
    remains active; a flat (None) signal clears the dedup so a later
    re-trigger alerts again.

    *atm_svc* is the ATM option service used for the GEX / ATM-strike /
    wall context.  It must be passed in when this runs on the scan worker
    thread, because ``st.session_state`` is not available there.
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
            # no spot yet, so the ATM strike is still appended.
            if not spot:
                try:
                    spot = float(last_15m["close"])
                except (TypeError, ValueError):
                    spot = 0.0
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
                if signal == "BUY":
                    target_strike = atm_strike + spacing
                    option_type, option_label = "C", "BUY CALL"
                else:
                    target_strike = atm_strike - spacing
                    option_type, option_label = "P", "BUY PUT"
                target_price = _fetch_option_mark(
                    display, option_type, target_strike, client, atm_svc
                )
                if target_price is not None:
                    option_str = f" | {option_label} {target_strike:g} @ {float(target_price):.2f}"
                else:
                    option_str = f" | {option_label} {target_strike:g} @ N/A"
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
            wall_str = f" | {' | '.join(wall_parts)}" if wall_parts else ""
            exp_part = ""
            if expiration:
                try:
                    exp_mmdd = datetime.strptime(
                        str(expiration)[:10], "%Y-%m-%d"
                    ).strftime("%m-%d")
                    exp_part = f" | Exp: {exp_mmdd}"
                except (TypeError, ValueError):
                    pass
            alert = (
                f"{emoji} {display} | MTF {signal} | {float(last_15m['close']):.2f} | "
                f"ADX {float(last_15m['adx']):.1f} | RSI {float(last_15m['rsi']):.1f} | "
                f"4H {trend} EMA200{gex_part}{option_str}{wall_str}{exp_part}"
            )
            alerts.append(alert)
            _mtf_state_set(display, signal)
            logger.info("MTF TELEGRAM ALERT generated: %s", alert)
        except Exception:
            logger.exception("MTF signal evaluation failed for %s", display)

    return alerts


def _mtf_scan_worker(tickers: list[str], client, atm_svc=None) -> None:
    global _mtf_scan_thread
    try:
        alerts = generate_mtf_telegram_alerts(
            tickers=tickers, client=client, atm_svc=atm_svc
        )
        if alerts:
            send_mtf_alerts(alerts)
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
    """Start a throttled background scan for the multi-timeframe signal.

    Safe to call on every UI tick: it only launches one worker every
    ``MTF_SCAN_INTERVAL_SECS`` and never blocks the calling fragment.

    *atm_svc* should be supplied from the Streamlit script thread so the
    worker can append GEX, the ATM strike and the GEX walls to each alert.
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
