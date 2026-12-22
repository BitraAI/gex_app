"""Shared ATM order-flow rendering used by both the main app page and
the dedicated Order Flow tab.

Kept free of any st.set_page_config / global app setup so it can be imported
safely from either entry point without re-running app.py's top-level code.
"""

import asyncio
import html
import logging
import random
import threading
import time as _time_mod
import streamlit as st
import pandas as pd
import pandas_ta_classic as ta
from collections import deque
from scripts._constants import (STREAM_SYMBOL_MAP, INDEX_QUOTE_MAP, TICKER_RETRY_COUNT,
                        FLOW_WATCHDOG_STALE_SECONDS,
                        ATM_SUBSCRIBE_BACKOFF_BASE, ATM_SUBSCRIBE_BACKOFF_RANGE)
from scripts._utils import compute_strike_increment, extract_quote_last, format_expiration, is_market_open
from scripts.option_streaming_service import _find_flow_for_display, _normalize_display_symbol, _get_stream_symbol
from scripts.client import fetch_quotes
from scripts.calculations import calculate_atm_strike, get_strike_spacing


# Per-ticker analytics cache + event-driven trigger tracking
_ticker_analytics_cache: dict[str, dict] = {}
_last_ref_price: dict[str, float] = {}   # last reference price for trigger
_last_recompute_ts: dict[str, float] = {}  # last wall recompute time (monotonic)
_last_full_recompute_ts: dict[str, float] = {}  # last full recompute time (monotonic)
_strike_inc: dict[str, float] = {}       # known strike increment per ticker

# GEX wall stability: consecutive wall refreshes where the wall strike held
# the same value.  A wall counts as STABLE only after it survived
# _WALL_STABLE_REFRESHES consecutive unchanged refreshes — a wall that
# jumped on the last recompute is treated as unconfirmed.  Used to gate the
# Spot cell coloring in the Order Flow grid.
_WALL_STABLE_REFRESHES = 2
_wall_stability: dict[str, dict] = {}


def _record_wall_stability(display_key: str, put_wall, call_wall) -> None:
    """Track wall stability for one ticker after a wall refresh.

    Called by both wall-refresh paths (_refresh_walls_for_symbol and
    _recompute_symbol) every time fresh walls are computed: an unchanged
    wall strike bumps its stable counter, a changed (or first-seen) wall
    resets it.
    """
    st_ = _wall_stability.setdefault(display_key, {})
    for side, val in (("put", put_wall), ("call", call_wall)):
        _key = f"_{side}_wall"
        if val is not None and st_.get(_key) is not None and val == st_.get(_key):
            st_[f"{_key}_count"] = st_.get(f"{_key}_count", 0) + 1
        else:
            st_[_key] = val
            st_[f"{_key}_count"] = 0


def _wall_is_stable(display_key: str, side: str) -> bool:
    """True when the ticker's GEX wall (side: 'put' / 'call') is confirmed
    STABLE — the same strike held for _WALL_STABLE_REFRESHES consecutive
    wall refreshes."""
    st_ = _wall_stability.get(display_key) or {}
    _key = f"_{side}_wall"
    return (
        st_.get(_key) is not None
        and st_.get(f"{_key}_count", 0) >= _WALL_STABLE_REFRESHES
    )


def get_strike_increment(display_key: str) -> float | None:
    """Chain-derived strike increment for a ticker, when known.

    Populated by the wall refresh paths from the option chain's strikes.
    Callers (e.g. Telegram wall-zone alerts) use it for spacing-relative
    zones and ATM offsets, falling back to ``get_strike_spacing(spot)``
    when the chain has not been seen yet.
    """
    if not display_key:
        return None
    key = _normalize_display_symbol(display_key)
    inc = _strike_inc.get(key)
    if inc is None:
        inc = _strike_inc.get(display_key)
    return inc

logger = logging.getLogger(__name__)

_FETCH_RETRIES = TICKER_RETRY_COUNT

# Wall recompute cadence (hybrid trigger):
#   - recompute when spot moves >= half a strike, or when MAX interval elapses
#   - but never more often than MIN interval per ticker (API throttle)
_WALL_RECOMPUTE_MIN_INTERVAL = 30.0    # sec — hard floor between wall refreshes
_WALL_RECOMPUTE_MAX_INTERVAL = 180.0   # sec — freshness floor in quiet markets
_WALL_FULL_RECOMPUTE_INTERVAL = 300.0  # sec — full analytics refresh

# Multi-timeframe (15m / 4h) gold signal shared by the Order Flow grid
# column and Telegram MTF alerts.  The rule set uses 15m momentum (ADX + RSI),
# 4h trend (close vs EMA 200) and a 20-bar 15m breakout; df_1h is accepted for
# signature compatibility but not used.
MTF_LOAD_TIMEFRAMES = ("15m", "4h")
# Only compute the indicators each timeframe's rule actually reads: ADX is
# the most expensive pandas_ta call, so the 4h/daily frames skip it and the
# 15m frame skips EMA(200).
MTF_FRAME_INDICATORS = {
    "1m": ("rsi",),
    "15m": ("rsi", "adx"),
    "4h": ("ema_200",),
    "1D": ("ema_200",),
}
MTF_ADX_LENGTH = 14
MTF_RSI_LENGTH = 14
MTF_EMA_LENGTH = 200
MTF_BREAKOUT_BARS = 20

# Throttle for the Order Flow grid's per-ticker gold signal cache (seconds).
_GOLD_SIGNAL_REFRESH_SECS = 60.0
_gold_signal_cache: dict[str, tuple[float, str | None]] = {}


def _kronos_device() -> str:
    """Preferred torch device for Kronos inference (GPU when present)."""
    try:
        import torch
        return "cuda:0" if torch.cuda.is_available() else "cpu"
    except Exception:
        return "cpu"


def ensure_kronos_forecaster():
    """Return the session's Kronos forecaster, loading it on first use.

    The model is heavy (weights load to GPU), so it is intentionally *not*
    created at import time — only when a forecast is actually requested.
    """
    s = st.session_state
    forecaster = s.get("kronos_forecaster")
    if forecaster is None:
        logger.info("[Kronos] Initializing forecaster (first use)")
        from model import Kronos, KronosTokenizer, KronosPredictor
        tokenizer = KronosTokenizer.from_pretrained('./model/kronos_tokenizer')
        model = Kronos.from_pretrained('./model/kronos_model')
        forecaster = KronosPredictor(
            model, tokenizer, device=_kronos_device(), max_context=512
        )
        s["kronos_forecaster"] = forecaster
        logger.info("[Kronos] Forecaster initialized")
    return forecaster


async def _fetch_quotes_with_retry(client, symbols, max_retries=None):
    """Fetch quotes with retry for transient HTTP errors (ReadError, timeout, etc.)."""
    if max_retries is None:
        max_retries = _FETCH_RETRIES
    for attempt in range(max_retries):
        try:
            return await fetch_quotes(client, symbols)
        except Exception:
            if attempt < max_retries - 1:
                await asyncio.sleep(ATM_SUBSCRIBE_BACKOFF_BASE + random.random() * ATM_SUBSCRIBE_BACKOFF_RANGE)
            else:
                raise


def _ensure_async_loop() -> asyncio.AbstractEventLoop:
    """Get or create the shared asyncio event loop (must match app.py)."""
    _ASYNC_LOOP = getattr(_ensure_async_loop, "_loop", None)
    if _ASYNC_LOOP is None:
        _ASYNC_LOOP = asyncio.new_event_loop()
        t = threading.Thread(target=_ASYNC_LOOP.run_forever, daemon=True)
        t.start()
        _ensure_async_loop._loop = _ASYNC_LOOP
    return _ASYNC_LOOP


def run_async(coro):
    """Run an async coroutine in the shared background event loop and
    return the result synchronously (blocking)."""
    loop = _ensure_async_loop()
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    return fut.result()


# ---------------------------------------------------------------------------
# Multi-timeframe (15m / 4h) gold signal
# ---------------------------------------------------------------------------

def _prepare_signal_frame(
    df: pd.DataFrame | None,
    indicators: tuple[str, ...] = ("ema_200", "rsi", "adx"),
) -> pd.DataFrame:
    """Add the indicator columns required by :func:`gold_trading_signal`.

    Columns are named exactly like the Candlesticks tab
    (``ema_200``, ``rsi``, ``adx``) so the Order Flow grid and Telegram alerts
    use the same formulas as the chart.  *indicators* limits the computation
    to the columns a caller actually reads.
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
    """Multi-timeframe BUY/SELL signal.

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


def _compute_gold_signal(ticker: str, client=None) -> str | None:
    """Evaluate :func:`gold_trading_signal` for one tracked ticker."""
    try:
        data_symbol = _data_symbol(ticker)
        df_15m = _load_signal_frame(data_symbol, "15m", client)
        df_4h = _load_signal_frame(data_symbol, "4h", client)
        return gold_trading_signal(df_15m, pd.DataFrame(), df_4h)
    except Exception:
        logger.debug("gold_trading_signal failed for %s", ticker, exc_info=True)
        return None


def _get_gold_signal(ticker: str, client=None) -> str | None:
    """Throttled per-ticker cache around :func:`_compute_gold_signal`."""
    display = _normalize_display_symbol(ticker)
    now = _time_mod.time()
    cached = _gold_signal_cache.get(display)
    if cached is not None and now - cached[0] < _GOLD_SIGNAL_REFRESH_SECS:
        return cached[1]
    signal = _compute_gold_signal(ticker, client)
    _gold_signal_cache[display] = (now, signal)
    return signal


def _new_ticker_flow_record(stream_symbol: str, expiration,
                            spot: float = 0.0, atm_strike: float = 0.0) -> dict:
    """Uniform ``_ticker_flows`` record initializer.

    Previously duplicated inline at two ``ensure_atm_streaming`` sites
    (one copy was missing the trailing keys — ``call_sym`` / ``put_sym`` /
    ``expiration2`` / ``print_history`` — which the trade handler's
    ``setdefault`` tolerates but the full record makes consistent)."""
    return {
        "stream_symbol": stream_symbol,
        "spot": spot,
        "atm_strike": atm_strike,
        "last_atm_reference": spot,
        "expiration": expiration,
        "call_wall": None,
        "put_wall": None,
        "call_sym": None,
        "put_sym": None,
        "call_bid": None,
        "call_ask": None,
        "put_bid": None,
        "put_ask": None,
        "bullish": 0,
        "bearish": 0,
        "expiration2": None,
        "print_history": deque(),
    }


def _refresh_spots(all_tickers, atm_svc, push_equity_spot: bool = False,
                   refresh_equity: bool = True) -> None:
    """Refresh index-level and ETF-proxy spots via throttled REST quotes.

    Single implementation shared by :func:`ensure_atm_streaming` and the
    candlestick fragment.  Both paths use the same ``_idx_spot_fetch_ts``
    and ``_spot_fetch_ts`` session-state gates so a 10 s window is never
    double-fetched regardless of which path fires first.
    """
    if atm_svc is None:
        return
    s = st.session_state
    now = _time_mod.time()

    # Index quotes (SPX, RUT, NDX) — the sole source for index-level spots.
    if now - s.get("_idx_spot_fetch_ts", 0.0) >= 10:
        s["_idx_spot_fetch_ts"] = now
        _idx_to_fetch = []
        _idx_disp = {}
        for _t in all_tickers:
            _t_upper = _normalize_display_symbol(_t)
            if _t_upper in INDEX_QUOTE_MAP:
                _iq = INDEX_QUOTE_MAP[_t_upper]
                _idx_to_fetch.append(_iq)
                _idx_disp[_iq] = _t_upper
        if _idx_to_fetch:
            try:
                idx_resp = run_async(_fetch_quotes_with_retry(s.client, _idx_to_fetch))
                for _iq, _disp_upper in _idx_disp.items():
                    qd = idx_resp.get(_iq, {}) or {}
                    qd2 = qd.get("quote", {}) or qd.get(_iq, {})
                    last = extract_quote_last(qd2)
                    if last is not None:
                        s.spot_cache[_disp_upper] = last
                        atm_svc.set_ticker_spot(_disp_upper, last)
            except Exception as e:
                logger.warning("[_refresh_spots] index quote fetch failed: %s", e)

    # ETF-proxy quotes: equity tickers take their spot from here; index
    # tickers use the proxy price only for OCC strike selection.
    if refresh_equity and now - s.get("_spot_fetch_ts", 0.0) >= 10:
        s["_spot_fetch_ts"] = now
        _stream_symbols = list(dict.fromkeys(
            _get_stream_symbol(t) for t in all_tickers
        ))
        try:
            quote_resp = run_async(fetch_quotes(s.client, _stream_symbols))
            for disp_sym in all_tickers:
                _disp_upper = _normalize_display_symbol(disp_sym)
                _sym = STREAM_SYMBOL_MAP.get(_disp_upper, _disp_upper)
                qd = quote_resp.get(_sym, {}) or {}
                quote = qd.get("quote", {}) or qd.get(_sym, {})
                last = extract_quote_last(quote)
                if last is None:
                    continue
                if _disp_upper in INDEX_QUOTE_MAP:
                    atm_svc.set_ticker_proxy_spot(_disp_upper, last)
                else:
                    s.spot_cache[_disp_upper] = last
                    if push_equity_spot:
                        atm_svc.set_ticker_spot(_disp_upper, last)
        except Exception as e:
            logger.warning("[_refresh_spots] spot pre-fetch failed: %s", e)


def ensure_atm_streaming(stream_symbol: str):
    """Start the equity + ATM option streaming services for ``stream_symbol``
    and register the ATM option volume service (subscribing to the front
    expiration).  Idempotent — safe to call on every render.

    Extracted from render_candlesticks so the dedicated ATM Order Flow page
    can start streaming on its own without re-running the whole chart render.
    Shared session state (streaming_service / atm_option_service) is reused.
    """
    s = st.session_state
    stream_symbol = STREAM_SYMBOL_MAP.get(stream_symbol.upper().lstrip("$"), stream_symbol)

    svc = s.get("streaming_service")
    if svc:
        if not svc.is_running:
            svc.start(stream_symbol)
        elif svc.symbol != stream_symbol:
            svc.stop()
            svc.start(stream_symbol)

    atm_svc = s.get("atm_option_service")
    # Register reconnect callback once so ATM options re-subscribe
    # automatically after the equity WebSocket reconnects.
    if svc and atm_svc and not getattr(atm_svc, "_reconnect_registered", False):
        async def _delayed_resubscribe(sc):
            """Wait briefly for the re-logged-in WebSocket to settle, then
            re-subscribe ATM options.  If that fails with a dead-connection
            error the flag will trigger a full re-registration on the next
            ensure_atm_streaming cycle."""
            await asyncio.sleep(2)
            if atm_svc.is_running:
                await atm_svc._do_subscribe(sc)

        def _on_equity_reconnect():
            sc = svc.get_stream_client()
            if sc is not None and atm_svc.is_running:
                asyncio.run_coroutine_threadsafe(
                    _delayed_resubscribe(sc), atm_svc._loop,
                )
        svc.on_reconnect(_on_equity_reconnect)
        atm_svc._reconnect_registered = True
    _sel_exp = s.get("selected_expiration", [])
    if isinstance(_sel_exp, str):
        _sel_exp = [_sel_exp]
    _first_exp = _sel_exp[0] if _sel_exp else None
    # Spec: always track the ATM *front* expiration.  If the user has not
    # manually selected an expiration (or it was cleared), fall back to the
    # nearest expiration in the loaded chain so the service still registers
    # and the bullish/bearish flow keeps updating.
    if _first_exp is None and s.get("expirations"):
        _front_exp = sorted(s["expirations"])[0]
        _first_exp = _front_exp
        s.selected_expiration = [_front_exp]

    _all_tickers = s.get("ticker_list", [])
    _current_sym = _normalize_display_symbol(s.get("symbol", ""))
    _normalized = {_normalize_display_symbol(t) for t in _all_tickers}
    if _current_sym and _current_sym not in _normalized:
        _all_tickers = list(_all_tickers) + [_current_sym]

    # Index-level and ETF-proxy spots (throttled ~10 s, shared gates with
    # the candlestick fragment).  Equity proxy spots only refresh while
    # the equity stream is connected.
    _refresh_spots(
        _all_tickers, atm_svc,
        refresh_equity=bool(svc and svc.is_connected and _first_exp),
    )

    if svc and svc.is_connected and atm_svc and _first_exp:

        # Refresh the ATM option marks for every tracked ticker every
        # ~2 s.  The streamed L1 bids only cover ATM strikes, and the
        # ATM marks are otherwise pushed only by the throttled analytics
        # recompute (30-180 s).  Quote the ATM OCC symbols in one batched
        # REST call.
        _last_opt_ts = s.get("_opt_price_fetch_ts", 0.0)
        if _time_mod.time() - _last_opt_ts >= 2:
            s["_opt_price_fetch_ts"] = _time_mod.time()
            _quote_map = {}
            for _t in _all_tickers:
                _t_upper = _normalize_display_symbol(_t)
                for _label, _occ in atm_svc.get_ticker_quote_symbols(_t_upper).items():
                    _quote_map.setdefault(_occ, (_t_upper, _label))
            if not _quote_map:
                # Silent-skip guard: no quote symbols means the ATM option
                # marks can never update — surface it (throttled) instead
                # of failing quietly.
                if _time_mod.time() - s.get("_opt_nosyms_log_ts", 0.0) >= 60:
                    s["_opt_nosyms_log_ts"] = _time_mod.time()
                    logger.info(
                        "[ensure_atm_streaming] no option quote symbols for %s "
                        "(missing ATM strike or expiration?)",
                        _all_tickers,
                    )
            if _quote_map:
                try:
                    _resp = run_async(fetch_quotes(s.client, list(_quote_map.keys())))
                    _per_ticker = {}
                    for _occ, (_tk, _label) in _quote_map.items():
                        _occ_clean = _occ.replace(" ", "")
                        qd = _resp.get(_occ) or _resp.get(_occ_clean) or {}
                        qq = (
                            qd.get("quote")
                            or qd.get(_occ)
                            or qd.get(_occ_clean)
                            or qd
                        )
                        if not isinstance(qq, dict):
                            continue
                        mark = extract_quote_last(qq, prefer_mark=True)
                        if mark is None:
                            continue
                        _per_ticker.setdefault(_tk, {})[_label] = mark
                    if not _per_ticker and _quote_map:
                        # Requested symbols but got nothing usable — log a
                        # sample of the response keys (throttled) so the
                        # key-mismatch is visible in the journal.
                        if _time_mod.time() - s.get("_opt_nomatch_log_ts", 0.0) >= 60:
                            s["_opt_nomatch_log_ts"] = _time_mod.time()
                            _sample = list(_resp.keys())[:3] if isinstance(_resp, dict) else type(_resp).__name__
                            logger.info(
                                "[ensure_atm_streaming] option quote refresh matched "
                                "0/%d symbols (resp keys sample: %r)",
                                len(_quote_map), _sample,
                            )
                    for _tk, _marks in _per_ticker.items():
                        _acall = _marks.get("call_atm")
                        _aput = _marks.get("put_atm")
                        if _acall is not None or _aput is not None:
                            atm_svc.set_ticker_option_prices(_tk, _acall, _aput)
                except Exception as e:
                    logger.warning("[ensure_atm_streaming] option quote refresh failed: %s", e)

        _was_reconnect = getattr(atm_svc, "_needs_reconnect", False)
        _need_register = (
            not atm_svc.is_running
            or atm_svc.symbol != stream_symbol
            or getattr(atm_svc, "_expiration", None) != _first_exp
            or _was_reconnect
        )
        if _need_register:
            sc = svc.get_stream_client()
            if sc is not None:
                atm_svc._needs_reconnect = False
                atm_svc.register(sc, stream_symbol, _first_exp)
            if _was_reconnect:
                return
            # Reset the index quote throttle so the next cycle
            # immediately re-fetches SPX/RUT/NDX spots that
            # register() wiped to 0.
            s["_idx_spot_fetch_ts"] = 0.0

        if svc.last_price and svc.last_price > 0:
            atm_svc.update_spot(svc.last_price)
            s.spot_cache[stream_symbol] = svc.last_price

        # Ensure all tickers from session state have entries in _ticker_flows.
        # When a ticker is added via fetch_data() the file is updated but
        # register() may not be called again (service already running), so
        # _init_all_tickers() never picks it up.  Without an entry in
        # _ticker_flows, get_ticker_spot() returns None.
        # Use _find_flow_for_display to find existing entries regardless of
        # key format.  If a matching entry exists under a different key
        # (e.g. "$SPX" vs "SPX"), remove any stale direct-key entry that
        # would shadow it in _find_flow_for_display's step-1 direct lookup.
        for _t in _all_tickers:
            _t_upper = _normalize_display_symbol(_t)
            with atm_svc._lock:
                # If a direct-key entry exists with spot<=0 but a variant
                # (e.g. "$SPX") carries the real data, remove the stale one
                # so _find_flow_for_display's step-1 direct lookup doesn't
                # shadow the correct entry that step 3 would find.
                _direct = atm_svc._ticker_flows.get(_t_upper)
                if _direct is not None and _direct.get("spot", 0) <= 0:
                    _has_variant = any(
                        k != _t_upper
                        and _normalize_display_symbol(k) == _t_upper
                        for k in atm_svc._ticker_flows
                    )
                    if _has_variant:
                        del atm_svc._ticker_flows[_t_upper]

                if not _find_flow_for_display(atm_svc._ticker_flows, _t_upper):
                    # Skip index symbols — their spot comes from REST API
                    # polling (ensure_atm_streaming or IndexSpotPoller), so
                    # creating a zero-spot entry here just yields a blank
                    # column until the next successful poll.
                    if _t_upper in INDEX_QUOTE_MAP:
                        continue
                    _stream = STREAM_SYMBOL_MAP.get(_t_upper, _t_upper)
                    atm_svc._ticker_flows[_t_upper] = _new_ticker_flow_record(
                        _stream, atm_svc._expiration)

        _spot_map = {}
        for _t in _all_tickers:
            _t_upper = _normalize_display_symbol(_t)
            if _t_upper in INDEX_QUOTE_MAP:
                continue
            if _t_upper in s.spot_cache:
                _spot_map[_t_upper] = s.spot_cache[_t_upper]
        if _spot_map:
            atm_svc.bulk_update_spots(_spot_map)

        # Update the walls for the current symbol from the latest analytics
        current_sym = _normalize_display_symbol(s.get("symbol", ""))
        if current_sym and s.get("analytics"):
            atm_svc = s.get("atm_option_service")
            if atm_svc:
                analytics = s.get("analytics")
                put_wall = analytics.get("put_wall")
                call_wall = analytics.get("call_wall")
                if put_wall is not None or call_wall is not None:
                    if current_sym not in atm_svc.tracked_tickers():
                        stream_sym = STREAM_SYMBOL_MAP.get(current_sym, current_sym)
                        spot = atm_svc.get_ticker_spot(current_sym) or 0.0
                        if spot > 0:
                            with atm_svc._lock:
                                if current_sym not in atm_svc._ticker_flows:
                                    atm_svc._ticker_flows[current_sym] = _new_ticker_flow_record(
                                        stream_sym, atm_svc._expiration,
                                        spot=spot,
                                        atm_strike=calculate_atm_strike(spot) if spot > 0 else 0.0)
                    # Now set the walls
                    atm_svc.set_ticker_walls(current_sym, put_wall, call_wall)
        
        # Force wall recomputes for all tracked non-index tickers if needed
        if atm_svc:
            tracked = atm_svc.tracked_tickers()
            now = _time_mod.monotonic()
            _client = atm_svc._client
            _loop = atm_svc._loop
            
            # First, check if any ticker needs a wall refresh
            for t_sym in tracked:
                t_upper = _normalize_display_symbol(t_sym)
                # Skip index symbols - their walls come from proxy options
                if t_upper in INDEX_QUOTE_MAP:
                    continue
                
                # Get spot for this ticker
                spot = atm_svc.get_ticker_spot(t_upper)
                if spot is None:
                    continue
                
                # Check if we need to schedule a wall refresh
                _ref = _last_ref_price.get(t_upper)
                _inc = _strike_inc.get(t_upper, 1.0)
                _last_re = _last_recompute_ts.get(t_upper, 0.0)
                _moved = _ref is None or abs(spot - _ref) >= _inc / 2
                _stale = (now - _last_re) >= _WALL_RECOMPUTE_MAX_INTERVAL
                
                # Force refresh if the ticker has no walls set yet, or if the interval has passed
                _current_ticker = _find_flow_for_display(atm_svc._ticker_flows, t_upper)
                has_walls = _current_ticker and (_current_ticker.get("put_wall") is not None or _current_ticker.get("call_wall") is not None)
                
                should_refresh = (
                    not has_walls or  # No walls set yet - force refresh
                    _moved or  # Spot moved enough
                    _stale  # Max interval elapsed
                ) and (now - _last_re >= _WALL_RECOMPUTE_MIN_INTERVAL)  # But respect min interval
                
                if should_refresh:
                    # Schedule a wall refresh for this ticker
                    _last_ref_price[t_upper] = spot
                    _last_recompute_ts[t_upper] = now
                    _last_full_recompute_ts[t_upper] = now  # Also trigger full recompute
                    if _client:
                        asyncio.run_coroutine_threadsafe(
                            _recompute_symbol(t_upper, _client, _loop, atm_svc), _loop,
                        )



def update_flow_cache():
    s = st.session_state
    atm_svc = s.get("atm_option_service")
    if atm_svc is None:
        return
    current_sym = _normalize_display_symbol(s.get("symbol", ""))
    tracked = atm_svc.tracked_tickers()
    _spot_map = {}
    _need_fetch = []

    # Check all tracked equity tickers for missing spots.
    # Index symbols (SPX, RUT, NDX) are updated exclusively via
    # REST Quote polling (IndexSpotPoller every 2s) — no fallback.
    for t_sym in tracked:
        t_upper = _normalize_display_symbol(t_sym)
        if t_upper in INDEX_QUOTE_MAP:
            continue
        if t_upper in s.spot_cache:
            _spot_map[t_upper] = s.spot_cache[t_upper]
        else:
            svc_spot = atm_svc.get_ticker_spot(t_upper)
            if svc_spot is not None and svc_spot > 0:
                _spot_map[t_upper] = svc_spot
            else:
                _need_fetch.append(t_upper)

    # Also ensure index symbols from ticker_list + current symbol are
    # refreshed via REST Quote polling even if the IndexSpotPoller
    # hasn't created an entry yet, and that missing spots for any
    # tracked symbol (index or equity) are fetched on grid render.
    _all_syms = list(s.get("ticker_list", []))
    if current_sym and current_sym not in {_normalize_display_symbol(x) for x in _all_syms}:
        _all_syms.append(current_sym)
    _need_fetch_set = set(_need_fetch)
    for _t in _all_syms:
        _t_upper = _normalize_display_symbol(_t)
        svc_spot = atm_svc.get_ticker_spot(_t_upper)
        if svc_spot is None or svc_spot <= 0:
            if _t_upper not in _need_fetch_set:
                _need_fetch.append(_t_upper)
                _need_fetch_set.add(_t_upper)
    # Fetch missing spots via REST
    if _need_fetch and s.get("client"):
        try:
            _idx_need = [sym for sym in _need_fetch if sym in INDEX_QUOTE_MAP]
            _eq_need = [sym for sym in _need_fetch if sym not in INDEX_QUOTE_MAP]
            loop = _ensure_async_loop()
            if _eq_need:
                fut = asyncio.run_coroutine_threadsafe(
                    _fetch_quotes_with_retry(s.client, _eq_need), loop,
                )
                quote_resp = fut.result()
                for disp_sym in _eq_need:
                    qd = quote_resp.get(disp_sym, {}) or {}
                    quote = qd.get("quote", {}) or qd.get(disp_sym, {})
                    last = extract_quote_last(quote)
                    if last is not None:
                        _spot_map[disp_sym] = last
                        s.spot_cache[disp_sym] = last
            if _idx_need:
                _idx_fetch_syms = [INDEX_QUOTE_MAP[sym] for sym in _idx_need]
                fut = asyncio.run_coroutine_threadsafe(
                    _fetch_quotes_with_retry(s.client, _idx_fetch_syms), loop,
                )
                idx_resp = fut.result()
                for disp_sym, iq in zip(_idx_need, _idx_fetch_syms):
                    qd = idx_resp.get(iq, {}) or {}
                    qd2 = qd.get("quote", {}) or qd.get(iq, {})
                    last = extract_quote_last(qd2)
                    if last is not None:
                        s.spot_cache[disp_sym] = last
                        # Use set_ticker_spot which auto-creates the _ticker_flows
                        # entry if it doesn't exist yet (unlike bulk_update_spots).
                        atm_svc.set_ticker_spot(disp_sym, last)
        except Exception:
            pass
    if _spot_map:
        atm_svc.bulk_update_spots(_spot_map)

    for t_sym in tracked:
        bf, brf = atm_svc.get_ticker_flow(t_sym)
        if bf is not None and brf is not None:
            s.flow_cache[t_sym] = {"bullish": bf, "bearish": brf}



# ---------------------------------------------------------------------------
# Streaming-driven wall refreshes (movement- and time-triggered)
# ---------------------------------------------------------------------------


def _maybe_schedule_wall_refresh(t_upper: str, spot: float, now: float,
                                 include_full: bool = False, atm_svc=None) -> None:
    """Hybrid wall-refresh trigger for ONE ticker.

      - fast path: lightweight wall refresh when price moves >= half a
        strike OR the freshness floor (MAX interval) elapses — throttled
        to at most once per MIN interval per ticker.
      - slow path (include_full=True): full recompute (analytics + IV rank
        + RV) at a fixed slower cadence so grid header data stays fresh.

    Writes the module-level throttle dicts (_last_ref_price,
    _last_recompute_ts, _last_full_recompute_ts, _strike_inc), so callers
    on different tabs (the Order Flow loop AND the Candlesticks
    fragment) share one cadence and never double-schedule a REST refresh
    for the same ticker.
    """
    _client = st.session_state.get("client")
    _loop = _ensure_async_loop()
    _ref = _last_ref_price.get(t_upper)
    _inc = _strike_inc.get(t_upper, 1.0)
    _last_re = _last_recompute_ts.get(t_upper, 0.0)
    _moved = _ref is None or abs(spot - _ref) >= _inc / 2
    _stale = (now - _last_re) >= _WALL_RECOMPUTE_MAX_INTERVAL
    if (_moved or _stale) and (_last_re == 0.0 or (now - _last_re) >= _WALL_RECOMPUTE_MIN_INTERVAL):
        _last_ref_price[t_upper] = spot
        _last_recompute_ts[t_upper] = now
        if _client:
            asyncio.run_coroutine_threadsafe(
                _refresh_walls_for_symbol(t_upper, _client, atm_svc), _loop,
            )
    if include_full and (now - _last_full_recompute_ts.get(t_upper, 0.0)) >= _WALL_FULL_RECOMPUTE_INTERVAL:
        _last_full_recompute_ts[t_upper] = now
        if _client:
            asyncio.run_coroutine_threadsafe(
                _recompute_symbol(t_upper, _client, _loop, atm_svc), _loop,
            )


def maybe_refresh_ticker_walls(display_symbol: str) -> None:
    """Public: schedule the lightweight wall refresh for one ticker.

    Called every Candlesticks-tab tick so the Resistance/Support lines on
    the candlestick chart track moving walls even while the Order Flow
    tab (whose refresh loop normally drives wall refreshes) is not open.
    The throttle state is SHARED with maybe_refresh_walls, so the
    total REST cadence stays capped at the MIN/MAX intervals per ticker.

    No-op when the ATM service, client, or a streaming spot is missing
    (the refresh needs a spot to compare against the last reference).
    """
    atm_svc = st.session_state.get("atm_option_service")
    if atm_svc is None or st.session_state.get("client") is None:
        return
    t_upper = _normalize_display_symbol(display_symbol)
    if not t_upper:
        return
    spot = atm_svc.get_ticker_spot(t_upper)
    if spot is None:
        return
    _maybe_schedule_wall_refresh(t_upper, spot, _time_mod.monotonic(),
                                 include_full=False, atm_svc=atm_svc)


def maybe_refresh_walls() -> None:
    """Inspect every tracked ticker's streaming spot and schedule hybrid
    wall refreshes (movement- and time-triggered; see
    _maybe_schedule_wall_refresh for the cadence rules).
    """
    s = st.session_state
    atm_svc = s.get("atm_option_service")
    if atm_svc is None:
        return
    now = _time_mod.monotonic()

    for t in atm_svc.tracked_tickers():
        t_upper = _normalize_display_symbol(t)
        spot = atm_svc.get_ticker_spot(t_upper)
        if spot is None:
            continue

        _maybe_schedule_wall_refresh(t_upper, spot, now, include_full=True, atm_svc=atm_svc)


# ---------------------------------------------------------------------------
# Periodic ticker poller
# ---------------------------------------------------------------------------

async def _compute_walls_for_symbol(client, symbol: str) -> dict | None:
    """Lightweight recompute: fetch chain + parse + compute analytics only.

    Used for frequent wall refreshes — skips rate-fetch extras, RV and
    IV-rank so the latest walls can be fetched much more often without
    hammering the API.  Returns ``None`` when the chain cannot be loaded.
    """
    from scripts.chain_parser import fetch_and_parse_chain
    from scripts.analytics import compute_analytics
    from scripts.chain_parser import _merge_etf_analytics

    _sym = symbol.upper().lstrip("$")
    is_index = _sym in STREAM_SYMBOL_MAP

    result = await fetch_and_parse_chain(
        client, symbol, include_quotes=True, is_index_symbol=is_index
    )

    if not result["data"] or result["spot"] <= 0:
        logger.warning("no option data for %s", symbol)
        return None

    analytics = compute_analytics(
        result["data"], result["spot"], r=result.get("r", 0.0), q=result.get("q", 0.0)
    )
    if result["etf_analytics"]:
        analytics = _merge_etf_analytics(analytics, result["etf_analytics"])

    return {
        "analytics": analytics,
        "spot": result["spot"],
        "data": result["data"],
    }


def _push_walls_to_service(display_key: str, analytics: dict, data: list[dict], atm_svc) -> None:
    """Push walls, expirations and ATM marks to the ATM service.

    Shared by the full recompute and the lightweight wall refresh so both
    paths keep the streaming service in sync identically.
    """
    if not atm_svc:
        _record_wall_stability(display_key,
                               analytics.get("put_wall"),
                               analytics.get("call_wall"))
        return

    _pw = analytics.get("put_wall")
    _cw = analytics.get("call_wall")
    _record_wall_stability(display_key, _pw, _cw)
    atm_svc.set_ticker_walls(display_key, _pw, _cw)

    _exps = sorted(set(e["expiration"] for e in data))
    if _exps:
        atm_svc.set_ticker_expiration(display_key, _exps[0])
        # Second-nearest expiration: a second ATM pair so the trade
        # stream spans both closest expiries.
        if len(_exps) > 1:
            atm_svc.set_ticker_expiration2(display_key, _exps[1])

    # Call/put marks at the ATM strike (for streaming quotes)
    _atm_k = analytics.get("atm_strike")
    _call_delta = None
    _put_delta = None
    if _atm_k:
        _atm_exps = sorted({e["expiration"] for e in data if e["strike"] == _atm_k})
        _call_mark = _put_mark = None
        if _atm_exps:
            _front = _atm_exps[0]
            for e in data:
                if e["strike"] == _atm_k and e["expiration"] == _front:
                    if e["type"] == "CALL" and _call_mark is None:
                        _call_mark = e.get("mark")
                        _call_delta = e.get("delta")
                    elif e["type"] == "PUT" and _put_mark is None:
                        _put_mark = e.get("mark")
                        _put_delta = e.get("delta")
        atm_svc.set_ticker_option_prices(display_key, _call_mark, _put_mark)
        # Delta values for index tickers ($SPX, $RUT, etc.) used by Net Flow.
        if _call_delta is not None or _put_delta is not None:
            atm_svc.set_ticker_atm_deltas(display_key, _call_delta, _put_delta)


async def _recompute_symbol(display_key: str, client, loop, atm_svc=None) -> None:
    """Event-driven: fetch chain and recompute full analytics for a ticker."""
    try:
        from scripts.chain_parser import compute_analytics_for_symbol
        
        _cache_key = display_key.split(":")[0]
        if _cache_key in STREAM_SYMBOL_MAP:
            api_symbol = f"${_cache_key}"
        else:
            api_symbol = display_key

        result = await compute_analytics_for_symbol(client, api_symbol)
        if result is None:
            return
        analytics = result["analytics"]
        rv, data, iv_rank = result.get("rv", 0.0), result["data"], result.get("iv_rank")

        _ticker_analytics_cache[_cache_key] = {
            "net_gex": analytics.get("net_gex"),
            "atm_iv": analytics.get("atm_iv"),
            "rv": rv,
            "iv_rank": iv_rank,
            "gamma_flip": analytics.get("gamma_flip"),
            "oi_vol_support": analytics.get("oi_vol_support"),
            "oi_vol_resistance": analytics.get("oi_vol_resistance"),
        }

        # Push walls and ATM option prices to the ATM service.
        # Use the normalized display key so _find_flow_for_display can
        # match the stored ticker key.
        _push_walls_to_service(display_key, analytics, data, atm_svc)

        _si = compute_strike_increment(data)
        if _si is not None:
            _strike_inc[display_key] = _si

    except Exception as exc:
        logger.warning("[%s] recompute failed: %s", display_key, exc)


async def _refresh_walls_for_symbol(display_key: str, client, atm_svc=None) -> None:
    """Lightweight wall refresh: fetch chain + recompute walls, then push
    the latest walls / expiration / ATM marks to the ATM service.

    Runs frequently (movement- and time-triggered) so the Order Flow grid
    always shows the freshest support/resistance without a full recompute.
    """
    try:
        _cache_key = display_key.split(":")[0]
        if _cache_key in STREAM_SYMBOL_MAP:
            api_symbol = f"${_cache_key}"
        else:
            api_symbol = display_key

        result = await _compute_walls_for_symbol(client, api_symbol)
        if result is None:
            return
        analytics, data = result["analytics"], result["data"]

        _push_walls_to_service(display_key, analytics, data, atm_svc)

        _si = compute_strike_increment(data)
        if _si is not None:
            _strike_inc[display_key] = _si
    except Exception as exc:
        logger.warning("[%s] wall refresh failed: %s", display_key, exc)


def render_market_status():
    """Display the market status indicator on the same header row as ATM Order Flow.
    
    This indicator should be displayed every fragment tick (every 2s) so it's
    always visible. The visual markup is lightweight and Streamlit-diffable,
    so it won't cause DOM flicker when re-rendered.

    Called from the Order Flow tab's render_flow_frag() function.
    """
    _open = is_market_open()
    _color = "#00cc96" if _open else "#E69500"
    _label = "Market Open" if _open else "Market Closed"
    st.markdown(
        f'<div style="display:flex;align-items:center;justify-content:flex-end;'
        f'gap:8px;margin-bottom:12px;">'
        f'<span style="font-size:35px;line-height:35px;color:{_color};">●</span>'
        f'<span style="font-size:22px;font-weight:500;">{_label}</span></div>',
        unsafe_allow_html=True,
    )


def render_flow_legend_and_style():
    """Inject only the CSS styles needed for the Order Flow grid.

    Called once per outer-fragment tick (every ~10 s) instead of every 2 s
    to prevent HTML-DOM flicker caused by re-injecting the same markup.

    Called from render_tabs_frag() in app.py to ensure styles are injected
    only once per session when the Order Flow tab is active.
    """
    st.markdown("""
    <style>
    div.flow-grid-wrap { width: 100%; overflow-x: auto; }
    table.flow-grid {
        width: 100%;
        table-layout: fixed;
        border-collapse: collapse;
        font-size: 12px;
        font-family: var(--font, "Source Sans Pro", sans-serif);
    }
    table.flow-grid thead th {
        padding: 6px 4px;
        text-align: center;
        vertical-align: bottom;
        white-space: normal;
        overflow-wrap: break-word;
        word-break: break-word;
        line-height: 1.15;
        font-weight: 600;
        color: var(--text-color, #31333f);
        background-color: var(--secondary-background-color, #f0f2f6);
        border-bottom: 1px solid var(--border-color, #e0e2e6);
        cursor: help;
    }
    table.flow-grid thead th[data-tooltip]::after {
        content: attr(data-tooltip);
        position: absolute;
        bottom: -35px;
        left: 50%;
        transform: translateX(-50%);
        background: rgba(0,0,0,0.8);
        color: white;
        padding: 4px 8px;
        border-radius: 4px;
        font-size: 10px;
        white-space: nowrap;
        opacity: 0;
        pointer-events: none;
        transition: opacity 0.2s;
        z-index: 1000;
    }
    table.flow-grid thead th[data-tooltip]:hover::after {
        opacity: 1;
    }
    table.flow-grid tbody td {
        padding: 4px 5px;
        color: var(--text-color, #31333f);
        white-space: nowrap;
        border-bottom: 1px solid var(--border-color, #e0e2e6);
    }
    table.flow-grid tbody td:first-child {
        text-align: left !important;
        font-weight: 600;
        white-space: normal;
    }
    table.flow-grid tbody tr:hover td {
        background-color: var(--secondary-background-color, #f7f8fa);
    }
    </style>
    """, unsafe_allow_html=True)


def render_atm_order_flow_grid():
    """Render the ATM Order Flow as an HTML table (mirrors the style of the
    main app's Options Data table): one row per tracked ticker with
    Bullish / Bearish flow, a coloured Status cell, and formatted numbers.

    Used by the Order Flow tab in the main app (wrapped in a refresh fragment).
    The legend and CSS style are rendered separately via
    ``render_flow_legend_and_style`` so they are not re-injected every tick.

    A plain HTML table (via ``st.markdown``) is used instead of
    ``st.dataframe`` because Streamlit's dataframe draws its headers on a
    canvas, which cannot wrap them; ``table-layout: fixed`` + wrapping
    headers keep all columns visible.

    The rendered HTML is cached in session state and only rebuilt when the
    underlying data actually changes.
    """
    s = st.session_state
    atm_svc = s.get("atm_option_service")

    update_flow_cache()

    tickers = s.get("ticker_list", [])
    rows = []
    if tickers:
        for t in tickers:
            t_upper = _normalize_display_symbol(t)
            if atm_svc:
                snap = atm_svc.get_ticker_snapshot(t_upper)
                if not snap:
                    continue
                spot = snap["spot"]
                put_wall_val = snap["put_wall"]
                call_wall_val = snap["call_wall"]
                expiration = atm_svc.get_ticker_expiration(t_upper)
            else:
                spot = put_wall_val = call_wall_val = expiration = None
            support_cell = (f'<span style="white-space: nowrap">$'
                            f"{put_wall_val:,.2f}</span>"
                            ) if put_wall_val is not None else ""
            resistance_cell = (f'<span style="white-space: nowrap">$'
                               f"{call_wall_val:,.2f}</span>"
                               ) if call_wall_val is not None else ""

            rows.append({
                "Ticker": t_upper,
                "Spot": spot,
                "Expiration": expiration,
                "GEX<br>Support": support_cell,
                "GEX<br>Resistance": resistance_cell,
                # Hidden keys (not rendered): raw GEX wall strikes for the
                # Spot-cell zone coloring (_spot_cell_colorer).
                "_put_wall": put_wall_val,
                "_call_wall": call_wall_val,
            })

            # Get per-ticker analytics cache for OI + Vol Support/Resistance
            _ticker_ana = _ticker_analytics_cache.get(t_upper.split(":")[0]) or {}
            rows[-1]["OI + Vol Support"] = _ticker_ana.get("oi_vol_support")
            rows[-1]["OI + Vol Resistance"] = _ticker_ana.get("oi_vol_resistance")
            rows[-1]["Gamma Flip"] = _ticker_ana.get("gamma_flip")
            rows[-1]["MTF_Signal"] = _get_gold_signal(t, s.get("client"))

    if not rows:
        st.info("No tickers tracked yet. Add tickers on the main GammaEx page first.")
        return

    # Hash the row data to detect whether anything actually changed.
    # Only meaningful data changes trigger re-render — this prevents flicker
    # caused by the table being re-drawn on every 2-second fragment tick.
    # Spot, the raw wall strikes and the wall-stability counters are hashed
    # too: they drive the Spot cell zone coloring.
    data_key = tuple(
        (r["Ticker"],
         r["Expiration"],
         r["GEX<br>Support"], r["GEX<br>Resistance"],
         r.get("Gamma Flip"),
         r.get("OI + Vol Support"), r.get("OI + Vol Resistance"),
         r.get("MTF_Signal"),
         r.get("Spot"), r.get("_put_wall"), r.get("_call_wall"),
         tuple(sorted((_wall_stability.get(r["Ticker"]) or {}).items())))
        for r in rows
    )
    data_hash = hash(data_key)

    cached_hash = s.get("_flow_styled_hash")
    cached_styled = s.get("_flow_styled")
    if data_hash == cached_hash and cached_styled is not None:
        st.markdown(cached_styled, unsafe_allow_html=True)
        return

    # ---- HTML table rendering ------------------------------------------ #
    # Streamlit's dataframe draws its column headers on a canvas, so CSS
    # cannot wrap them to fit all columns.  Render the grid as a plain
    # HTML table instead: `table-layout: fixed` distributes the tab width
    # evenly across the columns and the headers wrap onto multiple lines
    # (see render_flow_legend_and_style for the `.flow-grid` CSS).
    def _fmt_money(v):
        return f"${v:,.2f}" if v is not None else ""

    def _spot_cell_colorer(r):
        """SPOT column zone coloring — fires only inside a *stable* GEX
        wall range (zone width = strike spacing / 4):

        - GREEN: put wall (support) is stable and Put_Wall < spot
          < Put_Wall + spacing/4 (spot just above the put wall).
        - RED: call wall (resistance) is stable and Call_Wall - spacing/4
          < spot < Call_Wall (spot just below the call wall).
        """
        spot = r.get("Spot", 0.0)
        put_wall = r.get("_put_wall")
        call_wall = r.get("_call_wall")

        if not spot or (put_wall is None and call_wall is None):
            return ""

        # Zone width is a quarter of the strike spacing (chain-derived when
        # known, price-bucket heuristic as fallback).
        t_upper = _normalize_display_symbol(r.get("Ticker", "")) if r.get("Ticker") else None
        spacing = _strike_inc.get(t_upper) if t_upper else None
        if not spacing:
            spacing = get_strike_spacing(spot)
        zone = spacing * 0.25

        # GREEN — spot inside the stable GEX Put Wall range:
        # Put_Wall < Spot_Price < Put_Wall + (Strike_Spacing / 4)
        if (put_wall is not None and put_wall < spot < put_wall + zone
                and t_upper and _wall_is_stable(t_upper, "put")):
            return "background-color:#90EE90;"

        # RED — spot inside the stable GEX Call Wall range:
        # Call_Wall > Spot_Price > Call_Wall - (Strike_Spacing / 4)
        if (call_wall is not None and call_wall > spot > call_wall - zone
                and t_upper and _wall_is_stable(t_upper, "call")):
            return "background-color:#FFB6C1;"

        return ""

    def _gold_signal_colorer(r):
        """Green for BUY, red for SELL, uncolored on a flat signal."""
        signal = r.get("MTF_Signal")
        if signal == "BUY":
            return "background-color:#90EE90;"
        if signal == "SELL":
            return "background-color:#FFB6C1;"
        return ""

    cols = [
        ("Ticker", "left", None, None, None, None),
        ("Spot", "right", _fmt_money, _spot_cell_colorer, None, None),
        ("Expiration", "center", lambda v: html.escape(format_expiration(v)) if v else "", None, None, None),
        ("GEX<br>Support", "right", None, None, None, None),
        ("GEX<br>Resistance", "right", None, None, None, None),
        ("Gamma Flip", "right", lambda v: f"${v:,.2f}" if v is not None else "", None, None, None),
        ("OI + Vol Support", "right", lambda v: f"${v:,.2f}" if v is not None else "", None, None, None),
        ("OI + Vol Resistance", "right", lambda v: f"${v:,.2f}" if v is not None else "", None, None, None),
        ("MTF_Signal", "center", lambda v: v or "", _gold_signal_colorer, None,
         "Multi-timeframe BUY/SELL signal (15m ADX/RSI + breakout, 4h EMA 200)"),
    ]

    thead = ""
    for col in cols:
        name = col[0]
        tooltip = col[5] if len(col) > 5 else None
        tooltip_attr = f' data-tooltip="{html.escape(tooltip)}"' if tooltip else ""
        thead += f"<th{tooltip_attr}>{name}</th>"

    tbody = []
    for r in rows:
        cells = []
        for col in cols:
            name = col[0]
            align = col[1]
            fmt = col[2]
            colorer = col[3] if len(col) > 3 else None
            val = r.get(name)
            if fmt:
                text = fmt(val)
            else:
                text = str(val) if val is not None else ""
            style = colorer(r) if colorer else ""
            if align == "right":
                style += " text-align:right;"
            elif align == "center":
                style += " text-align:center;"
            cells.append(f'<td style="{style}">{text}</td>')
        tbody.append("<tr>" + "".join(cells) + "</tr>")
    table_html = (
        '<div class="flow-grid-wrap">'
        '<table class="flow-grid">'
        # Explicit column widths: equal split across the 9 visible columns.
        '<colgroup>'
        '<col style="width:11.11%"><col style="width:11.11%"><col style="width:11.11%">'
        '<col style="width:11.11%"><col style="width:11.11%">'
        '<col style="width:11.11%"><col style="width:11.11%"><col style="width:11.11%">'
        '<col style="width:11.11%">'
        '</colgroup>'
        f"<thead><tr>{thead}</tr></thead>"
        f"<tbody>{''.join(tbody)}</tbody>"
        "</table></div>"
    )

    s._flow_styled_hash = data_hash
    s._flow_styled = table_html
    st.markdown(table_html, unsafe_allow_html=True)


@st.fragment(run_every=2)
def render_flow_frag():
    """Renders the Walls grid with fast updates.

    Includes a watchdog: if no option ticks arrive for 60 s while the
    market is open, the feed is assumed dead and a reconnection is forced.
    """
    s = st.session_state
    if not s.get("client"):
        return
    stream_symbol = s.get("symbol", "SPY").upper().lstrip("$")
    mapped = STREAM_SYMBOL_MAP.get(stream_symbol, stream_symbol)

    # Watchdog: detect a silently dead option feed.  If the market is
    # open and no ticks have arrived for 60 s, force re-registration
    # so the next ensure_atm_streaming cycle re-subscribes everything.
    atm_svc = s.get("atm_option_service")
    if atm_svc and is_market_open() and atm_svc.is_running:
        if atm_svc.is_feed_stale(max_age_seconds=FLOW_WATCHDOG_STALE_SECONDS):
            logger.warning("[_flow_grid] watchdog: feed stale >60 s, forcing reconnect")
            atm_svc._needs_reconnect = True

    ensure_atm_streaming(mapped)
    hcol1, hcol2 = st.columns([7, 3])
    with hcol1:
        st.subheader("Walls")
        st.markdown("<div style='color:gray; font-size:0.85em; white-space:nowrap;'>Note: GEX Walls can be stale by afternoon – OI updates once per day. Above the gamma flip, walls hold more often; below it, the put wall is a weaker floor</div>", unsafe_allow_html=True)
    with hcol2:
        render_market_status()
    # CSS styles for the grid (only need to inject once)
    if "_flow_css_injected" not in s:
        render_flow_legend_and_style()
        s["_flow_css_injected"] = True
    render_atm_order_flow_grid()
    # Drive wall refreshes from the *streaming* spot the grid displays,
    # so the Support/Resistance lines track the live price in real time.
    maybe_refresh_walls()

    # Multi-timeframe (15m / 4h) BUY/SELL signal scan for every ticker
    # in ticker_list.  Throttled to once every 5 minutes and run on a worker
    # thread so candle refreshes never block this 2 s fragment.
    _maybe_send_mtf_telegram_alerts()


def _maybe_send_mtf_telegram_alerts() -> None:
    """Dispatch the Telegram alert scan for the tracked tickers.

    ``telegram_alerts.maybe_send_mtf_alerts`` owns the throttling and the
    worker thread; this wrapper only checks that Telegram is configured and
    snapshots the current ticker list / client.  The same scan evaluates the
    MTF BUY/SELL rules and the GEX wall-zone BUY CALL / BUY PUT rules.
    """
    try:
        from scripts import config
        if not (config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID):
            return

        from scripts import telegram_alerts

        telegram_alerts.maybe_send_mtf_alerts(
            tickers=list(st.session_state.get("ticker_list", [])),
            client=st.session_state.get("client"),
            atm_svc=st.session_state.get("atm_option_service"),
        )
    except ImportError:
        pass
    except Exception:
        logger.exception("MTF Telegram alert dispatch failed")
