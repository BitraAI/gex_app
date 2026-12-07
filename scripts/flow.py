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
from collections import deque
from scripts._constants import (STREAM_SYMBOL_MAP, INDEX_QUOTE_MAP, TICKER_RETRY_COUNT,
                        FLOW_WATCHDOG_STALE_SECONDS,
                        ATM_SUBSCRIBE_BACKOFF_BASE, ATM_SUBSCRIBE_BACKOFF_RANGE)
from scripts._utils import compute_strike_increment, extract_quote_last, format_expiration, is_market_open
from scripts.option_streaming_service import _find_flow_for_display, _normalize_display_symbol, _get_stream_symbol
from scripts.client import fetch_quotes
from scripts.calculations import calculate_atm_strike, get_strike_spacing

# Telegram alerts - module-level check for configuration
# (imports are done inside functions to avoid circular dependencies)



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

logger = logging.getLogger(__name__)

_FETCH_RETRIES = TICKER_RETRY_COUNT

# Wall recompute cadence (hybrid trigger):
#   - recompute when spot moves >= half a strike, or when MAX interval elapses
#   - but never more often than MIN interval per ticker (API throttle)
_WALL_RECOMPUTE_MIN_INTERVAL = 30.0    # sec — hard floor between wall refreshes
_WALL_RECOMPUTE_MAX_INTERVAL = 180.0   # sec — freshness floor in quiet markets
_WALL_FULL_RECOMPUTE_INTERVAL = 300.0  # sec — full analytics refresh

# Initialize Kronos forecast parameters
if "kronos_params" not in st.session_state:
    st.session_state["kronos_params"] = {
        "sample_count": 5,
        "temperature": 1.0,
        "top_p": 0.9
    }

# Initialize session state with default values (will be overridden by app_views.py checkbox)
if "kronos_enabled" not in st.session_state:
    st.session_state["kronos_enabled"] = True

# Initialize session state for Kronos parameters based on selected ticker
current_ticker = st.session_state.get("symbol", "SPY")
lookback_key = f"kronos_lookback_{current_ticker}"
pred_len_key = f"kronos_predlen_{current_ticker}"

if lookback_key not in st.session_state:
    st.session_state[lookback_key] = 240

if pred_len_key not in st.session_state:
    st.session_state[pred_len_key] = 12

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

    _all_tickers = s.get("ticker_history", [])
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

        # Refresh the wall-strike marks for every tracked ticker every
        # ~2 s.  The streamed L1 bids only cover ATM strikes, and the wall
        # marks are otherwise pushed only by the throttled analytics
        # recompute (30-180 s), which makes the grid look frozen.  Quote
        # the ATM and wall-strike OCC symbols in one batched REST call.
        _last_opt_ts = s.get("_opt_price_fetch_ts", 0.0)
        if _time_mod.time() - _last_opt_ts >= 2:
            s["_opt_price_fetch_ts"] = _time_mod.time()
            _quote_map = {}
            for _t in _all_tickers:
                _t_upper = _normalize_display_symbol(_t)
                for _label, _occ in atm_svc.get_ticker_quote_symbols(_t_upper).items():
                    _quote_map.setdefault(_occ, (_t_upper, _label))
            if not _quote_map:
                # Silent-skip guard: no quote symbols means the Call/Put
                # Price columns can never update — surface it (throttled)
                # instead of failing quietly.
                if _time_mod.time() - s.get("_opt_nosyms_log_ts", 0.0) >= 60:
                    s["_opt_nosyms_log_ts"] = _time_mod.time()
                    logger.info(
                        "[ensure_atm_streaming] no option quote symbols for %s "
                        "(missing walls/ATM strike or expiration?)",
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
                        _pwc = _marks.get("put_wall_call")
                        _cwp = _marks.get("call_wall_put")
                        _cwc = _marks.get("call_wall_call")
                        _pwp = _marks.get("put_wall_put")
                        if _pwc is not None or _cwp is not None or _cwc is not None or _pwp is not None:
                            atm_svc.set_ticker_wall_prices(_tk, _pwc, _cwp, _cwc, _pwp)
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

    # Also ensure index symbols from ticker_history + current symbol are
    # refreshed via REST Quote polling even if the IndexSpotPoller
    # hasn't created an entry yet, and that missing spots for any
    # tracked symbol (index or equity) are fetched on grid render.
    _all_syms = list(s.get("ticker_history", []))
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


def _update_kronos_forecast() -> None:
    """Refresh the Kronos forecast cache for every tracked ticker.

    Each ticker uses the timeframe, lookback and prediction length selected
    for it in the Candlesticks tab (falling back to the chart's current
    timeframe and the tab defaults when the ticker was never opened there).
    """
    import pandas as pd
    from pathlib import Path

    s = st.session_state

    forecaster = ensure_kronos_forecaster()

    logger.info("[_update_kronos_forecast] Starting forecast update process")

    # Check if outside market hours and warn user
    if not is_market_open():
        logger.info("[_update_kronos_forecast] Current time is outside market hours (after-hours or pre-market)")

    try:
        # Historical candles are written by scripts/client.py to the repo-level
        # ``candles/`` directory (see CANDLE_CACHE_DIR there).  Keep the two in
        # sync so forecasts can actually find the parquet files.
        CANDLE_CACHE_DIR = Path(__file__).resolve().parent.parent / "candles"

        # Get all tracked tickers
        ticker_history = s.get("ticker_history", [])
        if not ticker_history or not ticker_history[0]:
            logger.info("[_update_kronos_forecast] No tickers tracked yet, skipping forecast update")
            return

        logger.info(f"[_update_kronos_forecast] Updating Kronos forecasts for {len(ticker_history)} tickers")

        # Forecast sampling settings (shared); timeframe/lookback/pred_len are
        # resolved per ticker from the Candlesticks tab below.
        _kronos_params = s.get("kronos_params", {})
        sample_count = _kronos_params.get("sample_count", 5)
        temperature = _kronos_params.get("temperature", 1.0)
        top_p = _kronos_params.get("top_p", 0.9)

        # Fallbacks for tickers that have no per-ticker selection yet: inherit
        # whatever is currently selected in the Candlesticks tab.
        current_symbol = s.get("symbol", "SPY")
        current_timeframe = s.get("candle_timeframe", "5m")
        default_lookback = int(s.get(f"kronos_lookback_{current_symbol}", 240) or 240)
        default_pred_len = int(s.get(f"kronos_predlen_{current_symbol}", 12) or 12)

        logger.info(
            f"[_update_kronos_forecast] Running Kronos sampling: "
            f"sample_count={sample_count}, temperature={temperature}, top_p={top_p}"
        )

        # Initialize forecast cache if not exists
        if "kronos_forecasts_cache" not in s:
            s["kronos_forecasts_cache"] = {}

        def _ticker_param(ticker_name, prefix, default):
            """Read a Candlesticks-tab control for a ticker (with/without '$')."""
            for name in (ticker_name, ticker_name.lstrip("$")):
                value = s.get(f"{prefix}_{name}")
                if value:
                    return value
            return default

        # Generate forecasts for each tracked ticker
        for ticker in ticker_history:
            # Per-ticker controls from the Candlesticks tab. Its widgets store
            # state under "<control>_<symbol>" keys, so each ticker keeps its
            # own timeframe / lookback / prediction length.
            alt_ticker = ticker.lstrip("$")  # index symbols are stored without "$"

            timeframe = _ticker_param(ticker, "candle_timeframe_select", current_timeframe)
            lookback = int(_ticker_param(ticker, "kronos_lookback", default_lookback))
            pred_len = int(_ticker_param(ticker, "kronos_predlen", default_pred_len))

            logger.info(
                f"[_update_kronos_forecast] Processing ticker: {ticker} "
                f"(timeframe={timeframe}, lookback={lookback}, pred_len={pred_len})"
            )

            # Resolve the parquet file for this ticker's timeframe. If the
            # selected timeframe is missing, fall back through the other
            # supported timeframes (and try the $-less ticker name too).
            fallback_order = ["1m", "2m", "5m", "15m", "30m", "1h", "4h", "1d", "1w", "1M"]
            candidate_timeframes = [timeframe] + [tf for tf in fallback_order if tf != timeframe]

            parquet_path = None
            effective_timeframe = timeframe
            for tf in candidate_timeframes:
                for name in (ticker, alt_ticker):
                    test_path = CANDLE_CACHE_DIR / f"{name}_{tf}.parquet"
                    if test_path.exists():
                        parquet_path = test_path
                        effective_timeframe = tf
                        break
                if parquet_path is not None:
                    break

            if parquet_path is None:
                logger.warning(f"[_update_kronos_forecast] No parquet file found for ticker: {ticker}")
                continue

            if effective_timeframe != timeframe:
                logger.info(
                    f"[_update_kronos_forecast] Using {effective_timeframe} parquet file for "
                    f"{ticker} as fallback (selected {timeframe})"
                )

            logger.info(f"[_update_kronos_forecast] Loading historical data from: {parquet_path}")

            # Load parquet file
            try:
                historical_df = pd.read_parquet(parquet_path)
            except Exception as e:
                logger.warning(f"[_update_kronos_forecast] Failed to load parquet file for {ticker}: {e}")
                continue

            logger.info(f"[_update_kronos_forecast] Loaded {len(historical_df)} rows for {ticker}")

            # Fit the lookback to the data actually available.
            lookback = min(lookback, len(historical_df))
            if lookback < 2:
                logger.warning(f"[_update_kronos_forecast] Insufficient data for {ticker}: {len(historical_df)} rows, skipping")
                continue

            historical_df = historical_df.tail(lookback).copy().reset_index(drop=True)

            logger.info(f"[_update_kronos_forecast] Using {len(historical_df)} bars for {ticker}")

            # Generate forecast at the ticker's timeframe interval using the
            # shared helper so Order Flow and the Candlesticks tab always
            # produce identically-shaped forecasts.
            from model.prediction import forecast_dataframe

            pred_df = forecast_dataframe(
                historical_df,
                effective_timeframe,
                lookback,
                pred_len,
                predictor_obj=forecaster,
                sample_count=int(sample_count),
                temperature=float(temperature),
                top_p=float(top_p),
                verbose=False,
            )

            if pred_df is not None and len(pred_df) > 0 and "close" in pred_df.columns:
                current_close = float(historical_df["close"].iloc[-1])
                predicted_close = float(pred_df["close"].iloc[-1])
                change_pct = (
                    (predicted_close - current_close) / current_close * 100.0
                    if current_close else 0.0
                )
                forecast_summary = {
                    "change_pct": change_pct,
                    "current_close": current_close,
                    "predicted_close": predicted_close,
                    "timeframe": effective_timeframe,
                    "lookback": lookback,
                    "pred_len": pred_len,
                }
                entry = {
                    "forecast_df": pred_df,
                    "forecast_summary": forecast_summary,
                }
                # Consumers (Order Flow table, Telegram alerts) look tickers up
                # by display-normalized name ("SPX"), while ticker_history may
                # hold the $-prefixed form ("$SPX"). Store both so the
                # prediction is always found.
                _cache_key = _normalize_display_symbol(ticker)
                s["kronos_forecasts_cache"][_cache_key] = entry
                if _cache_key != ticker:
                    s["kronos_forecasts_cache"][ticker] = entry
                logger.info(
                    f"[_update_kronos_forecast] ✓ Forecast updated for {ticker}: "
                    f"timeframe={effective_timeframe}, lookback={lookback}, "
                    f"pred_len={pred_len}, change_pct={change_pct:.2f}%"
                )
            else:
                logger.warning(f"[_update_kronos_forecast] Forecast generation returned no data for {ticker}")

        logger.info("[_update_kronos_forecast] ✓ All tickers forecast updates complete")

    except Exception as e:
        logger.warning("[_update_kronos_forecast] Failed to update Kronos forecasts: %s", e, exc_info=True)


def _update_kronos_forecast_for_ticker(ticker: str) -> None:
    """Update Kronos forecast for a single ticker by temporarily narrowing ticker_history."""
    s = st.session_state
    original_history = s.get("ticker_history", []).copy()
    try:
        # Temporarily set history to just this ticker so _update_kronos_forecast processes it
        s["ticker_history"] = [ticker]
        _update_kronos_forecast()
    finally:
        # Restore original history
        if original_history:
            s["ticker_history"] = original_history
        else:
            s.pop("ticker_history", None)


def _maybe_update_kronos_on_zone() -> None:
    """If spot enters a stable GEX wall support/resistance zone, refresh Kronos forecast and send Telegram alert."""
    s = st.session_state
    atm_svc = s.get("atm_option_service")
    if not atm_svc:
        return

    ticker_history = s.get("ticker_history", [])
    if not ticker_history:
        return

    # Track last update and zone entry state
    _zone_last_update = s.get("_kronos_zone_last_update", {})
    _zone_state = s.get("_kronos_zone_state", {})
    now = _time_mod.time()
    min_interval = 60  # seconds

    # Telegram config check
    telegram_configured = False
    try:
        from scripts import config
        telegram_configured = bool(config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID)
    except Exception:
        pass

    for t in ticker_history:
        t_upper = _normalize_display_symbol(t)
        snap = atm_svc.get_ticker_snapshot(t_upper)
        if not snap:
            continue
        spot = snap.get("spot")
        put_wall = snap.get("put_wall")
        call_wall = snap.get("call_wall")
        if not spot or spot <= 0:
            continue

        spacing = get_strike_spacing(spot)
        zone = spacing * 0.25

        in_put_zone = (
            put_wall is not None
            and put_wall < spot < put_wall + zone
            and _wall_is_stable(t_upper, "put")
        )
        in_call_zone = (
            call_wall is not None
            and call_wall > spot > call_wall - zone
            and _wall_is_stable(t_upper, "call")
        )

        in_zone = in_put_zone or in_call_zone
        side = "put" if in_put_zone else "call" if in_call_zone else None
        wall_price = put_wall if in_put_zone else call_wall if in_call_zone else None

        prev = _zone_state.get(t_upper, {"in_zone": False, "side": None})
        prev_in_zone = prev.get("in_zone", False)
        prev_side = prev.get("side")

        zone_entry = in_zone and (not prev_in_zone or prev_side != side)

        if in_zone:
            last = _zone_last_update.get(t_upper, 0)
            need_refresh = zone_entry or (now - last >= min_interval)
            if need_refresh:
                logger.info(f"[Kronos Zone] Spot in {'put' if in_put_zone else 'call'} zone for {t_upper} (spot={spot:.2f}). Refreshing Kronos forecast.")
                try:
                    _update_kronos_forecast_for_ticker(t_upper)
                    _zone_last_update[t_upper] = now

                    # Get forecast for alert
                    forecast_val = None
                    kronos_cache = s.get("kronos_forecasts_cache", {})
                    entry = kronos_cache.get(t_upper)
                    if entry and entry.get("forecast_df") is not None:
                        try:
                            df = entry["forecast_df"]
                            if len(df) > 0 and "close" in df.columns:
                                forecast_val = float(df["close"].iloc[-1])
                        except Exception:
                            forecast_val = None

                    # Send Telegram alert on zone entry
                    if zone_entry and telegram_configured and forecast_val is not None:
                        try:
                            from scripts import telegram_alerts
                            zone_type = "Support" if side == "put" else "Resistance"
                            alert_msg = (
                                f"ZONE ENTRY | {t_upper} | Spot: {spot:.2f} | "
                                f"{zone_type}: {wall_price:.2f} | Kronos Forecast: ${forecast_val:.2f}"
                            )
                            telegram_alerts.send_telegram_alerts([alert_msg])
                            logger.info(f"[Kronos Zone] Telegram alert sent for {t_upper} zone entry.")
                        except Exception as e:
                            logger.warning(f"[Kronos Zone] Failed to send Telegram alert for {t_upper}: {e}", exc_info=True)

                    logger.info(f"[Kronos Zone] Kronos forecast refreshed for {t_upper} due to zone {'entry' if zone_entry else 'update'}.")
                except Exception as e:
                    logger.warning(f"[Kronos Zone] Failed to refresh Kronos forecast for {t_upper}: {e}", exc_info=True)

            # Update zone state
            _zone_state[t_upper] = {"in_zone": True, "side": side}
        else:
            # Reset state when leaving zone
            if prev_in_zone:
                _zone_state[t_upper] = {"in_zone": False, "side": None}

    s["_kronos_zone_last_update"] = _zone_last_update
    s["_kronos_zone_state"] = _zone_state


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
    """Push walls, expirations, ATM marks and wall-strike marks to the ATM service.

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

    # Option marks at the key wall strikes and extended strikes for Telegram.
    atm_svc.set_ticker_wall_prices(
        display_key,
        analytics.get("put_wall_call_price"),
        analytics.get("call_wall_put_price"),
        analytics.get("call_wall_mark"),
        analytics.get("put_wall_mark"),
        analytics.get("put_wall_plus_spacing_call_price"),
        analytics.get("call_wall_minus_spacing_put_price"),
    )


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

    # Manual refresh button for the per-ticker Kronos forecast cache
    if st.button(
        "🔄 Refresh All Kronos Forecasts",
        help="Recompute Kronos forecasts for every tracked ticker",
        key="refresh_kronos_forecast_flow",
    ):
        try:
            ensure_kronos_forecaster()

            if s.get("kronos_enabled", True):
                _update_kronos_forecast()
                st.success("✅ Kronos forecasts refreshed!")

                # Display refresh results with bullish/bearish coloring
                kronos_forecasts = s.get("kronos_forecasts_cache", {})
                if kronos_forecasts:
                    with st.container():
                        st.markdown("### Refresh Results")
                        results_data = []
                        for ticker, forecast_data in kronos_forecasts.items():
                            if forecast_data is not None and "forecast_df" in forecast_data:
                                pred_df = forecast_data["forecast_df"]
                                if pred_df is not None and len(pred_df) > 0:
                                    # Get the first (open) and last (close) prediction values
                                    if len(pred_df) > 0:
                                        open_val = pred_df.iloc[0].get("close", None)
                                        close_val = pred_df.iloc[-1].get("close", None)

                                        if open_val is not None and close_val is not None:
                                            # Determine prediction direction
                                            if close_val > open_val:
                                                direction = "Bullish 🟢"
                                                color = "color: #28a745; font-weight: bold;"
                                            elif close_val < open_val:
                                                direction = "Bearish 🔴"
                                                color = "color: #dc3545; font-weight: bold;"
                                            else:
                                                direction = "Neutral ⚪"
                                                color = "color: #6c757d; font-weight: bold;"

                                            change_pct = ((close_val - open_val) / open_val * 100) if open_val != 0 else 0
                                            results_data.append({
                                                "Ticker": ticker,
                                                "Open": open_val,
                                                "Close": close_val,
                                                "Change %": f"{change_pct:+.2f}%",
                                                "Direction": direction
                                            })

                        if results_data:
                            st.dataframe(
                                pd.DataFrame(results_data),
                                column_config={
                                    "Direction": st.column_config.TextColumn(
                                        "Direction",
                                        help="Bullish (close > open) = 🟢 | Bearish (close < open) = 🔴 | Neutral = ⚪"
                                    ),
                                    "Change %": st.column_config.NumberColumn(
                                        "Change %",
                                        format="%.2f%%",
                                        help="Percentage change from open to close prediction"
                                    )
                                },
                                use_container_width=True,
                                hide_index=True
                            )
                        else:
                            st.info("No forecast data available yet.")
            else:
                st.warning("⚠️ Kronos forecast is disabled. Enable it in the sidebar to compute forecasts.")
                logger.info("[Manual Refresh] Kronos disabled; skipping forecast update")
        except Exception as e:
            st.error(f"❌ Failed to refresh forecast: {e}")
            logger.error(f"[Manual Refresh] Error: {e}", exc_info=True)

    tickers = s.get("ticker_history", [])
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
                "Support": support_cell,
                "Resistance": resistance_cell,
                # Hidden keys (not rendered): raw GEX wall strikes for the
                # Spot-cell zone coloring (_spot_cell_colorer).
                "_put_wall": put_wall_val,
                "_call_wall": call_wall_val,
            })

            # Get per-ticker analytics cache for OI + Vol Support/Resistance
            _ticker_ana = _ticker_analytics_cache.get(t_upper.split(":")[0]) or {}
            rows[-1]["OI + Vol Support"] = _ticker_ana.get("oi_vol_support")
            rows[-1]["OI + Vol Resistance"] = _ticker_ana.get("oi_vol_resistance")

            # Get Kronos prediction for this ticker
            kronos_forecasts = s.get("kronos_forecasts_cache", {})
            if t_upper in kronos_forecasts:
                forecast_data = kronos_forecasts[t_upper].get("forecast_df")
                if forecast_data is not None and len(forecast_data) > 0 and "close" in forecast_data.columns:
                    latest_close = float(forecast_data["close"].iloc[-1])
                    latest_open = float(forecast_data["close"].iloc[0]) if len(forecast_data) > 0 else None
                    rows[-1]["Kronos Forecast"] = latest_close
                    rows[-1]["Kronos Forecast Open"] = latest_open  # kept for legacy
                else:
                    rows[-1]["Kronos Forecast"] = None
                    rows[-1]["Kronos Forecast Open"] = None
            else:
                rows[-1]["Kronos Forecast"] = None
                rows[-1]["Kronos Forecast Open"] = None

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
         r["Support"], r["Resistance"],
         r.get("Kronos Forecast"),
         r.get("OI + Vol Support"), r.get("OI + Vol Resistance"),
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

    def _kronos_forecast_colorer(r):
        """Kronos Forecast column coloring based on prediction vs spot:
        
        - GREEN: predicted close > spot (upward movement expected)
        - RED: predicted close <= spot (downward or flat movement expected)
        - Default: no color applied if forecast or spot is unavailable
        """
        forecast = r.get("Kronos Forecast")
        spot = r.get("Spot")

        if forecast is None or spot is None:
            return ""

        # Check if predicted close > spot for bullish prediction (green)
        if forecast > spot:
            return "background-color:#90EE90;"  # Light green for bullish

        # Predicted close <= spot for bearish/flat prediction (red)
        return "background-color:#FFB6C1;"  # Light red for bearish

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

    cols = [
        ("Ticker", "left", None, None, None, None),
        ("Spot", "right", _fmt_money, _spot_cell_colorer, None, None),
        ("Expiration", "center", lambda v: html.escape(format_expiration(v)) if v else "", None, None, None),
        ("Support", "right", None, None, None, None),
        ("Resistance", "right", None, None, None, None),
        ("Kronos Forecast", "right", lambda v: f"${v:,.2f}" if v is not None else "", _kronos_forecast_colorer, None, None),
        ("OI + Vol Support", "right", lambda v: f"${v:,.2f}" if v is not None else "", None, None, None),
        ("OI + Vol Resistance", "right", lambda v: f"${v:,.2f}" if v is not None else "", None, None, None),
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
            if fmt:
                text = fmt(r[name])
            else:
                text = str(r[name]) if r[name] is not None else ""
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
        # Explicit column widths: equal split across the 8 visible columns.
        '<colgroup>'
        '<col style="width:12.5%"><col style="width:12.5%"><col style="width:12.5%">'
        '<col style="width:12.5%"><col style="width:12.5%">'
        '<col style="width:12.5%"><col style="width:12.5%"><col style="width:12.5%">'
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
    """Renders the Order Flow grid with fast updates.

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
    st.subheader("Order Flow")
    # Market status indicator at the header row
    render_market_status()
    # CSS styles for the grid (only need to inject once)
    if "_flow_css_injected" not in s:
        render_flow_legend_and_style()
        s["_flow_css_injected"] = True
    render_atm_order_flow_grid()
    # Drive wall refreshes from the *streaming* spot the grid displays,
    # so the Support/Resistance lines track the live price in real time.
    maybe_refresh_walls()
    
    # Auto-refresh Kronos forecast when spot enters a stable GEX wall zone
    _maybe_update_kronos_on_zone()
    
    # Generate and send Telegram alerts for qualifying BUY signals
    _maybe_send_telegram_alerts()


def _maybe_send_telegram_alerts() -> None:
    """Generate and send Telegram alerts if any qualify.
    
    Called by render_flow_frag() to check for BUY CALL/PUT conditions
    and send alerts via Telegram if configured.
    """
    # Check if Telegram is configured (import locally to avoid circular deps)
    try:
        from scripts import config
        telegram_configured = bool(config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID)
        if not telegram_configured:
            return
        
        # Import telegram_alerts module
        from scripts import telegram_alerts
        alerts = telegram_alerts.generate_telegram_alerts()
        if alerts:
            telegram_alerts.send_telegram_alerts(alerts)
    except ImportError:
        # telegram_alerts not available, silently skip
        pass
