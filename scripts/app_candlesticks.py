"""Candlesticks tab extracted verbatim from app.py.

``TIMEFRAMES`` (UI timeframe selectbox schema) and the 2 s
``render_candlesticks_frag`` fragment.  Render order inside the fragment is
load-bearing (title row -> controls -> constant chart host -> payload ->
caption); do not reorder.
"""
import logging

import pandas as pd
import streamlit as st

from scripts import client as client_mod
from scripts._constants import STREAM_SYMBOL_MAP, INDEX_SYMBOLS
from scripts._utils import floor_dataframe_timestamps, compute_current_bucket
from scripts.client import load_candle_cache
from scripts.chart_component import render_chart, render_chart_host
from scripts.flow import (
    _ticker_analytics_cache,
    ensure_atm_streaming,
    ensure_kronos_forecaster,
    maybe_refresh_ticker_walls,
)
from scripts.option_streaming_service import _normalize_display_symbol
from scripts.app_data import _candles_need_refresh, refresh_candles

logger = logging.getLogger(__name__)


TIMEFRAMES = {
    "1m": "1min", "2m": "2min", "5m": "5min", "15m": "15min",
    "30m": "30min", "1h": "1h", "4h": "4h", "1d": "1D", "1w": "1W", "1M": "1ME",
}


@st.fragment(run_every=2)
def render_candlesticks_frag():
    s = st.session_state
    if not s.get("client"):
        st.info("Initialize authentication to load data")
        return

    # Title row: tab title on the left, Support/Resistance levels in center, Net Flow and Flow Ratio on the right.
    atm_svc = s.get("atm_option_service")
    _sym = s.get("symbol", "SPY").upper().lstrip("$")

    # Get analytics from cache to extract Support/Resistance values
    # (OI + Vol composite levels from flow.py's analytics cache)
    _ticker_ana = _ticker_analytics_cache.get(_sym) or {}

    oi_vol_support = _ticker_ana.get("oi_vol_support")
    oi_vol_resistance = _ticker_ana.get("oi_vol_resistance")

    # Chart status indicator
    _status = None
    
    # Build Support/Resistance display text — OI + Vol composite levels
    # (highest-scoring strike of OI x 0.30 + Volume x 0.70 per strike)
    support_text = ""
    if oi_vol_support is not None:
        support_text = f"Support: {oi_vol_support:.2f} "

    resistance_text = ""
    if oi_vol_resistance is not None:
        resistance_text = f"Resistance: {oi_vol_resistance:.2f} "

    all_support_resistance = f"OI + Vol - {support_text}{resistance_text}".strip()
    
    st.markdown(
        '<div style="display:flex;align-items:center;justify-content:space-between;'
        'gap:12px;margin:0 0 10px 0;">'
        '<h2 style="margin:0;font-size:1.5rem;">Candlesticks</h2>'
        '<div style="flex:1;min-width:200px;text-align:center;">'
        f'<span style="color:#666;">{all_support_resistance}</span>'
        '</div>'
        '</div>',
        unsafe_allow_html=True,
    )

    # Main content container for controls and chart
    candles_container = st.container()
    with candles_container:
        # Only show historical data, no live streaming controls
        symbol = s.get("symbol", "SPY")

        # Create row layout for controls - timeframe and indicators
        row1, row2 = st.columns([1, 3])

        with row1:
            # Update timeframe in session state when changed
            timeframe = st.selectbox(
                "Timeframe",
                list(TIMEFRAMES.keys()),
                index=2,
                label_visibility="collapsed",
                width=100,
                key=f"candle_timeframe_select_{symbol}",
            )
            if timeframe != s.get("candle_timeframe", "5m"):
                s["candle_timeframe"] = timeframe

        with row2:
            indicator_options = ["SMA 20", "SMA 50", "EMA 20", "EMA 50", "EMA 200", "Volume Profile", "VWAP", "Half Trend", "Volume", "Andean Squeeze", "Exponential Envelopes"]
            selected_indicators = st.multiselect(
                "Indicators",
                indicator_options,
                default=["Andean Squeeze", "Exponential Envelopes", "EMA 50"],
                label_visibility="collapsed",
                key=f"candle_indicators_{symbol}",
            )

        # Kronos Lookback, Prediction Length, and Refresh Forecast button on one line
        col1, col2, col3 = st.columns([1, 1, 1])
        with col1:
            # Kronos Lookback slider
            lookback = st.slider(
                "Kronos Lookback",
                min_value=128,
                max_value=500,
                value=240,
                step=4,
                key=f"kronos_lookback_{symbol}",
                help="Number of historical periods to use for Kronos predictions"
            )

        with col2:
            # Kronos Prediction Length slider
            pred_len = st.slider(
                "Prediction Length",
                min_value=12,
                max_value=120,
                value=12,
                step=12,
                key=f"kronos_predlen_{symbol}",
                help="Number of predictions to generate"
            )

        with col3:
            # Manual refresh button for Kronos forecast
            if st.button(
                "🔄 Refresh Kronos Forecast",
                help="Manually refresh Kronos forecast",
                key=f"refresh_kronos_forecast_{symbol}",
            ):
                try:
                    import model.prediction as pred_mod

                    s = st.session_state
                    current_ticker = symbol
                    current_timeframe = timeframe
                    lookback_value = s.get(f"kronos_lookback_{current_ticker}", 240)
                    pred_len_value = s.get(f"kronos_predlen_{current_ticker}", 12)

                    # Ensure the Kronos predictor is loaded before forecasting.
                    # Reuse the single session-wide forecaster so we don't
                    # hold two copies of the model in memory.
                    if getattr(pred_mod, "predictor", None) is None:
                        pred_mod.predictor = ensure_kronos_forecaster()

                    # Generate prediction with selected parameters
                    logger.info(f"[Candlesticks] Generating Kronos forecast for {current_ticker} ({current_timeframe})")
                    pred_df, formatted_df, expected_return, max_drawdown, volatility = pred_mod.generate_prediction(
                        current_ticker, current_timeframe, lookback_value, pred_len_value
                    )

                    # Current price is the last *historical* close (the same
                    # baseline generate_prediction used for expected return),
                    # not the first predicted bar's open.
                    _hist = s.get("candle_dataframes", {}).get(
                        f"{current_ticker}|{current_timeframe}"
                    )
                    if _hist is None or _hist.empty:
                        _hist = load_candle_cache(current_ticker, current_timeframe)
                    current_price = (
                        float(_hist["close"].iloc[-1]) if not _hist.empty else None
                    )
                    pred_close = (
                        pred_df['close'].iloc[-1]
                        if len(pred_df) > 0 and 'close' in pred_df.columns
                        else None
                    )

                    # Store results in session state; they are rendered below
                    # the candlestick chart / indicators.
                    s[f"kronos_result_{symbol}"] = {
                        "ok": True,
                        "ticker": current_ticker,
                        "timeframe": current_timeframe,
                        "formatted": formatted_df,
                        "current_price": current_price,
                        "predicted_price": pred_close,
                        "expected_return": expected_return,
                        "max_drawdown": max_drawdown,
                        "volatility": volatility,
                    }

                except Exception as e:
                    s[f"kronos_result_{symbol}"] = {"ok": False, "error": str(e)}
                    logger.error(f"[Candlesticks] Error: {e}", exc_info=True)

        # Refresh the cache from the API when the existing on-disk bars are
        # stale relative to the user's chosen timeframe. The chart fragment
        # renders every 1s, so we need a gate that doesn't hammer the TDA REST
        # endpoint on every render. We use the parquet's own last-bar
        # timestamp as the freshness indicator: for intraday charts, refresh
        # when the last bar is older than ~2 timeframe buckets (so a 1m
        # chart refreshes when the cache is ~2 min old — never more than a
        # couple bars behind); for D/W/M, refresh when the last bar is more
        # than 10 minutes old.
        try:
            _probe = client_mod.load_last_cached_timestamp(symbol, timeframe)
        except Exception:
            _probe = pd.DataFrame()
        forced_refresh = False
        if not _probe.empty:
            last_bar_dt = pd.to_datetime(_probe["datetime"].iloc[-1], unit='ms', utc=True)
            now_dt = pd.Timestamp.now(tz="UTC")
            tf_minutes = (client_mod.TIMEFRAMES.get(timeframe) or {}).get("minutes")
            if tf_minutes is None:
                stale_threshold_secs = 600  # 10 minutes for D/W/M
            else:
                # 2 TF-buckets, with a 60-second floor so we don't slam the
                # API more than once per minute for very small TFs.
                stale_threshold_secs = max(60, tf_minutes * 60 * 2)
            age_secs = (now_dt - last_bar_dt).total_seconds()
            forced_refresh = age_secs > stale_threshold_secs

        # If the sidebar Refresh button was just clicked for the current
        # symbol, force a fresh candle pull regardless of cache staleness.
        _force_refresh_symbol = s.get("_force_candle_refresh")
        if _force_refresh_symbol == symbol:
            s["_force_candle_refresh"] = None
            forced_refresh = True

        # Also short-circuit if the client isn't ready — refresh can't help.
        client_ok = s.get("client") is not None
        if client_ok and (forced_refresh or _candles_need_refresh(symbol, timeframe)):
            try:
                refresh_candles(symbol, timeframe)
            except Exception:
                logger.exception("Candlestick refresh failed for %s %s", symbol, timeframe)

        # Prefer the frame already held in session state (stored by
        # refresh_candles / prefetch_daily_candles) over a Parquet re-read:
        # this fragment ticks every 2s and pd.read_parquet from disk on every
        # tick was the largest constant cost in the render path.
        historical_df = s.candle_dataframes.get(f"{symbol}|{timeframe}")
        if historical_df is None or historical_df.empty:
            historical_df = load_candle_cache(symbol, timeframe)

        # --- Build chart DataFrame ---
        chart_df = pd.DataFrame()
        chart_label = ""

        if not historical_df.empty:
            recent = historical_df.tail(500).dropna(subset=["open", "high", "low", "close"])
            chart_df = recent[["datetime", "open", "high", "low", "close", "volume"]].copy()
            # Remove duplicate datetime entries from historical data
            chart_df = chart_df.drop_duplicates(subset=["datetime"], keep="last")
            chart_label = f"Historical {timeframe}"
        else:
            historical_df = s.candle_dataframes.get(f"{symbol}|1d")
            if historical_df is None or historical_df.empty:
                historical_df = load_candle_cache(symbol, "1d")
            if not historical_df.empty:
                recent = historical_df.tail(500).dropna(subset=["open", "high", "low", "close"])
                chart_df = recent[["datetime", "open", "high", "low", "close", "volume"]].copy()
                # Remove duplicate datetime entries from historical data
                chart_df = chart_df.drop_duplicates(subset=["datetime"], keep="last")
                chart_label = f"No {timeframe} cache — daily"
            else:
                st.info("Load data to see historical data")
                return

        if chart_df.empty:
            st.info("No data available")
            return

        # --- Start streaming services (equity + ATM option) ---
        # ensure_atm_streaming() also refreshes index/proxy spots through the
        # shared ~10 s REST gates, so the candlestick fragment does not need
        # its own copy of the quote-polling logic.
        stream_symbol = STREAM_SYMBOL_MAP.get(symbol.upper().lstrip("$"), symbol)
        ensure_atm_streaming(stream_symbol)

        # Feed spot from equity stream to ATM option service
        # Normalize chart_df["datetime"] to int64 for merging
        chart_df["datetime"] = chart_df["datetime"].astype("int64")

        svc = s.get("streaming_service")

        # Merge streaming OHLC + buy_vol/sell_vol into chart df when available.
        # Streaming aggregates ticks into 1-second buckets keyed on ms timestamps.
        # We floor each streaming bucket to the selected timeframe's boundary, so
        # ticks accumulate inside the user's chosen bar (e.g., 5m chart: all ticks
        # between 10:30 and 10:35 belong to the 10:30 bar). Only the *last* bar
        # of the chart gets live-updated on every 1-second fragment tick — every
        # historical bar before it keeps its original OHLC unchanged.
        # Only merge streaming data when the streamed symbol matches the chart
        # symbol exactly (no proxy remapping). Index symbols (SPX, RUT, NDX)
        # are streamed via their ETF equivalents (SPY, IWM, QQQ), but those
        # have completely different price scales — merging them would produce
        # nonsensical candlesticks, so skip the merge for proxy streams.
        _sym_norm_chart = _normalize_display_symbol(symbol)
        _merge_streaming = svc and svc.is_running and svc.symbol == stream_symbol and _sym_norm_chart == stream_symbol
        if _merge_streaming:
            try:
                stream_df = svc.get_candles()
                if not stream_df.empty and not chart_df.empty:
                    stream_df = stream_df.reset_index()
                    stream_df["datetime"] = stream_df["datetime"].astype("int64")
                    # Floor streaming 1s bars to the user's timeframe boundary so
                    # live ticks update the current historical bar.
                    tf_minutes = (client_mod.TIMEFRAMES.get(timeframe) or {}).get("minutes")
                    stream_df = floor_dataframe_timestamps(stream_df, "datetime", timeframe, tf_minutes)
                    # Aggregate streaming bars per (timeframe-aligned) timestamp
                    stream_agg = stream_df.groupby("datetime").agg({
                        "open": "first", "high": "max", "low": "min", "close": "last",
                        "volume": "sum",
                        "buy_vol": "sum", "sell_vol": "sum",
                    }).reset_index()

                    chart_df = chart_df.drop_duplicates(subset=["datetime"], keep="last")
                    chart_df = chart_df.sort_values("datetime").reset_index(drop=True)
                    # Rightmost historical timestamp — every historical bar at or
                    # before this point stays untouched; only the live/last bar of
                    # the chart is updated with streaming ticks each fragment tick.
                    last_hist_time = int(chart_df["datetime"].iloc[-1])
                    # Current (rightmost) timeframe bucket aligned to the user's
                    # TF. Use the SAME flooring logic applied to live ticks above
                    # so the live-last-bucket timestamp matches what
                    # stream_agg["datetime"] uses (US/Eastern day boundary for
                    # daily/weekly/monthly; intraday-aligned bucket otherwise).
                    current_bucket = compute_current_bucket(timeframe, tf_minutes)
                    # The "live last bar" is whichever bucket is furthest right:
                    # the current timeframe bucket, or the most recent historical
                    # bar (when the cache is ahead of the wall clock for any
                    # reason). Live ticks floored to this bucket merge into the
                    # existing bar; newer buckets append as brand-new bars.
                    live_last_time = max(last_hist_time, current_bucket)

                    # Split live aggregates into cohorts:
                    #   (a) buckets <= last_hist_time AND != live_last_time —
                    #       these match existing historical bars. Per spec ("before
                    #       last bar maintain historical values") we DISCARD their
                    #       live aggregates and keep the historical OHLC intact.
                    #   (b) buckets strictly newer than last_hist_time but earlier
                    #       than live_last_time — closed streaming bars that the
                    #       historical cache hasn't picked up yet. There's no
                    #       historical row to merge with, so they're added as new
                    #       standalone bars between the historical bars and the
                    #       live/last bar.
                    #   (c) the bucket at live_last_time — gets merged with any
                    #       historical row at this timestamp to form the updated
                    #       last bar.
                    #   (d) buckets strictly newer than live_last_time — appended
                    #       as brand-new bars past the right edge.
                    last_bucket_agg = stream_agg[stream_agg["datetime"] == live_last_time]
                    new_bars_agg = stream_agg[stream_agg["datetime"] > live_last_time]
                    closed_between = stream_agg[
                        (stream_agg["datetime"] > last_hist_time) &
                        (stream_agg["datetime"] < live_last_time)
                    ]

                    # Capture the historical row at live_last_time BEFORE removing
                    # it, so we can merge live OHLC into its snapshot.
                    hist_last_row = chart_df[chart_df["datetime"] == live_last_time]
                    hist_last_snapshot = (
                        hist_last_row.iloc[0].to_dict() if not hist_last_row.empty else None
                    )
                    # Remove only the matching historical row (if any) at the live
                    # last-bucket timestamp; every earlier historical bar stays.
                    chart_df = chart_df[chart_df["datetime"] != live_last_time]

                    # Build the updated last bar:
                    #   - If a historical row exists at live_last_time AND we have
                    #     live ticks: merge them (preserves historical open, takes
                    #     max(high)/min(low), live close replaces close, volume
                    #     sums).
                    #   - If only live ticks exist (e.g., current bucket is newer
                    #     than any historical bar): the live aggregate alone is the
                    #     new last bar.
                    #   - If only a historical row exists (no live ticks landing in
                    #     this bucket yet): keep the historical row as-is.
                    last_bar = pd.DataFrame()
                    if not last_bucket_agg.empty:
                        live_row = last_bucket_agg.iloc[0]
                        if hist_last_snapshot is not None:
                            merged_open = hist_last_snapshot["open"]
                            merged_high = max(hist_last_snapshot["high"], live_row["high"])
                            merged_low = min(hist_last_snapshot["low"], live_row["low"])
                            merged_close = live_row["close"]
                            hv = hist_last_snapshot.get("volume", 0)
                            lv = live_row.get("volume", 0)
                            hv = 0 if (hv is None or hv != hv) else hv
                            lv = 0 if (lv is None or lv != lv) else lv
                            merged_volume = float(hv) + float(lv)
                        else:
                            merged_open = live_row["open"]
                            merged_high = live_row["high"]
                            merged_low = live_row["low"]
                            merged_close = live_row["close"]
                            lv = live_row.get("volume", 0)
                            merged_volume = float(0 if (lv is None or lv != lv) else lv)
                        last_bar = pd.DataFrame([{
                            "datetime": live_last_time,
                            "open": float(merged_open),
                            "high": float(merged_high),
                            "low": float(merged_low),
                            "close": float(merged_close),
                            "volume": float(merged_volume),
                            "buy_vol": int(live_row.get("buy_vol", 0) or 0),
                            "sell_vol": int(live_row.get("sell_vol", 0) or 0),
                        }])
                    elif hist_last_snapshot is not None:
                        # No live ticks in this bucket yet — fall back to the
                        # untouched historical last bar.
                        last_bar = pd.DataFrame([hist_last_snapshot])

                    # Assemble final chart_df in chronological order: historical
                    # bars (unchanged) + closed streaming bars that landed between
                    # the cache and the live bucket (new bars formed during this
                    # streaming session but not yet refreshed into cache) + the
                    # merged/updated last bar + any newer streaming bars that
                    # arrived past the current bucket boundary.
                    parts = [chart_df]
                    if not closed_between.empty:
                        parts.append(closed_between)
                    if not last_bar.empty:
                        parts.append(last_bar)
                    if not new_bars_agg.empty:
                        parts.append(new_bars_agg)
                    chart_df = pd.concat(parts, ignore_index=True)
                    chart_df = chart_df.sort_values("datetime").reset_index(drop=True)
                    # Scale trailing cap to the timeframe so today + recent days
                    # remain visible at intraday granularities.
                    max_bars = 1500 if tf_minutes else 500
                    if len(chart_df) > max_bars:
                        chart_df = chart_df.tail(max_bars).reset_index(drop=True)
            except Exception:
                pass

        # ---- Index symbols (SPX, RUT, NDX): build a live bar from the real
        # index spot poll (s.spot_cache, updated every ~2s by the $SPX etc.
        # fetch above) and merge it into the chart so $SPX/$RUT/$NDX
        # candlesticks update like equities. Index symbols cannot be streamed
        # via the equity WebSocket (Schwab only supports LEVELONE_EQUITIES for
        # real equities, not indices), so we fall back to REST polling. Today's
        # intraday bars between the last cached bar and now are NOT invented
        # here — the historical cache must be refreshed by the API fetch above;
        # synthesizing bars from the 60s spot window would produce fake OHLC. ---- #
        _sym_norm_idx = _normalize_display_symbol(symbol)
        if _sym_norm_idx in INDEX_SYMBOLS and not chart_df.empty:
            try:
                _atm_svc = s.get("atm_option_service")
                _idx_spot = _atm_svc.get_ticker_spot(_sym_norm_idx) if _atm_svc else None
                if _idx_spot is None:
                    _idx_spot = s.spot_cache.get(_sym_norm_idx)
                if _idx_spot is not None and float(_idx_spot) > 0:
                    _idx_spot = float(_idx_spot)
                    _tf_min_idx = (client_mod.TIMEFRAMES.get(timeframe) or {}).get("minutes")
                    _live_bucket_idx = compute_current_bucket(timeframe, _tf_min_idx)
                    chart_df = chart_df.sort_values("datetime").reset_index(drop=True)
                    _last_hist_time_idx = int(chart_df["datetime"].iloc[-1])
                    _live_last_time_idx = max(_last_hist_time_idx, _live_bucket_idx)
                    _hist_at_live_idx = chart_df[chart_df["datetime"] == _live_last_time_idx]
                    _hist_snapshot_idx = _hist_at_live_idx.iloc[0].to_dict() if not _hist_at_live_idx.empty else None
                    chart_df = chart_df[chart_df["datetime"] != _live_last_time_idx]
                    if _hist_snapshot_idx is not None:
                        _o_idx = _hist_snapshot_idx["open"]
                        _h_idx = max(_hist_snapshot_idx["high"], _idx_spot)
                        _l_idx = min(_hist_snapshot_idx["low"], _idx_spot)
                        _vol_idx = _hist_snapshot_idx.get("volume", 0) or 0
                    else:
                        _o_idx = _h_idx = _l_idx = _idx_spot
                        _vol_idx = 0
                    _live_bar_idx = pd.DataFrame([{
                        "datetime": _live_last_time_idx,
                        "open": float(_o_idx),
                        "high": float(_h_idx),
                        "low": float(_l_idx),
                        "close": float(_idx_spot),
                        "volume": float(_vol_idx),
                    }])
                    chart_df = pd.concat([chart_df, _live_bar_idx], ignore_index=True).sort_values("datetime").reset_index(drop=True)
                    _max_bars_idx = 1500 if _tf_min_idx else 500
                    if len(chart_df) > _max_bars_idx:
                        chart_df = chart_df.tail(_max_bars_idx).reset_index(drop=True)
            except Exception:
                pass

        # Persist in session state. chart_df["datetime"] stays as int64 ms because
        # chart_component.render_chart converts it to UNIX-seconds time keys for
        # lightweight-charts (with the proper EST offset).
        chart_df = chart_df.drop_duplicates(subset=["datetime"], keep="last").sort_values("datetime").reset_index(drop=True)
        s.candlestick_data = chart_df
        s.candlestick_label = chart_label

        # --- Render lightweight-charts streaming candlestick ---
        df = s.candlestick_data

        # Build the candle list for chart_component.render_chart. Keep datetime as
        # int64 ms so the streaming 1-second bars are uniquely keyed on time.
        # Casts are vectorized (column-wise) instead of per-cell Python loops —
        # this runs on every ~2 s chart tick over up to 1500 rows.
        _extra_cols = [c for c in ["buy_vol", "sell_vol",
                                   "call_buy_vol", "call_sell_vol",
                                   "put_buy_vol", "put_sell_vol",
                                   "total_buy_vol", "total_sell_vol"]
                       if c in df.columns]
        base_cols = ["datetime", "open", "high", "low", "close"]
        if "volume" in df.columns:
            base_cols.append("volume")
        _payload = df[base_cols + _extra_cols]
        _payload = _payload.assign(
            datetime=_payload["datetime"].astype("int64"),
            open=_payload["open"].astype(float),
            high=_payload["high"].astype(float),
            low=_payload["low"].astype(float),
            close=_payload["close"].astype(float),
        )
        if "volume" in _payload.columns:
            # NaN volume -> 0.0 (same rule as the old per-row cast)
            _payload["volume"] = _payload["volume"].astype(float).fillna(0.0)
        for ac in _extra_cols:
            _num = pd.to_numeric(_payload[ac], errors="coerce")
            # int(v) truncates (same as the old int() cast); NaN/inf -> None,
            # which the JS consumer treats exactly like an absent key.
            # dtype=object keeps ints as ints and None as None (a plain list
            # assignment would coerce None -> NaN and int -> float).
            _payload[ac] = pd.Series(
                [int(v) if (isinstance(v, (int, float)) and v == v) else None for v in _num],
                index=_payload.index, dtype=object,
            )
        candles_payload = _payload.to_dict("records")

        last_close = float(df["close"].iloc[-1]) if not df.empty else None

        # Call/Put wall horizontal lines (Resistance = Call Wall, Support =
        # Put Wall). Prefer the LIVE walls from the ATM streaming service:
        # they are recomputed from the option chain by the shared hybrid
        # wall-refresh trigger (movement-/staleness-driven, REST-throttled),
        # so the dashed lines on the chart move whenever the walls move.
        # Fall back to the session analytics snapshot (set on a full
        # Refresh) per-level until the live walls arrive.
        _analytics = s.get("analytics") or {}
        maybe_refresh_ticker_walls(_sym_norm_chart)
        _cw = None
        _pw = None
        _wall_svc = s.get("atm_option_service")
        if _wall_svc is not None:
            try:
                _cw = _wall_svc.get_ticker_call_wall(_sym_norm_chart)
                _pw = _wall_svc.get_ticker_put_wall(_sym_norm_chart)
            except Exception:
                _cw = None
                _pw = None
        if _cw is None:
            _cw = _analytics.get("call_wall")
        if _pw is None:
            _pw = _analytics.get("put_wall")

        # Persistent chart host (constant element): keeps the chart DOM alive
        # even on ticks without candle data, so it never "disappears".
        render_chart_host()

        # Chart payload (data) is rendered inside candles_container
        # This updates the chart data every tick without recreating the chart DOM
        if candles_payload:
            render_chart(
                candles_payload,
                indicators=selected_indicators,
                call_wall=_cw,
                put_wall=_pw,
                last_close=last_close,
                status=_status,
                symbol=symbol,
            )
        st.caption(f"{s.candlestick_label} bars ({len(s.candlestick_data)})")

        # --- Kronos forecast results (rendered below the chart + indicators) ---
        _kronos_result = s.get(f"kronos_result_{symbol}")
        if _kronos_result:
            if _kronos_result.get("ok"):
                st.success(
                    f"Kronos forecast refreshed for "
                    f"{_kronos_result.get('ticker', symbol)} "
                    f"({_kronos_result.get('timeframe', timeframe)})!"
                )
                if _kronos_result.get("formatted") is not None:
                    _kronos_display = _kronos_result["formatted"].copy()
                    _ohlc_cols = [c for c in ("open", "high", "low", "close") if c in _kronos_display.columns]
                    if _ohlc_cols:
                        _kronos_display[_ohlc_cols] = _kronos_display[_ohlc_cols].round(2)
                    if "volume" in _kronos_display.columns:
                        _kronos_display["volume"] = _kronos_display["volume"].round(0)
                    # Color close column: green if > Spot/current_price else red
                    current_price = _kronos_result.get("current_price")
                    if "close" in _kronos_display.columns and current_price is not None:
                        def _color_close(v):
                            if pd.isna(v):
                                return ""
                            try:
                                return "background-color:#90EE90;" if float(v) > float(current_price) else "background-color:#FFB6C1;"
                            except Exception:
                                return ""
                        fmt = {}
                        for col in ("open", "high", "low", "close"):
                            if col in _kronos_display.columns:
                                fmt[col] = "{:.2f}"
                        if "volume" in _kronos_display.columns:
                            fmt["volume"] = "{:.0f}"
                        styled_df = _kronos_display.style.map(_color_close, subset=["close"]).format(fmt)
                        st.dataframe(styled_df, hide_index=True, use_container_width=True)
                    else:
                        # Apply formatting even without coloring
                        fmt = {}
                        for col in ("open", "high", "low", "close"):
                            if col in _kronos_display.columns:
                                fmt[col] = "{:.2f}"
                        if "volume" in _kronos_display.columns:
                            fmt["volume"] = "{:.0f}"
                        styled_df = _kronos_display.style.format(fmt)
                        st.dataframe(styled_df, hide_index=True, use_container_width=True)
                st.markdown(f"**Summary for {_kronos_result.get('ticker', symbol)}:**")
                if _kronos_result.get("current_price") is not None:
                    st.markdown(f"Current Price: ${_kronos_result['current_price']:.2f}")
                if _kronos_result.get("predicted_price") is not None:
                    st.markdown(f"Predicted Price: ${_kronos_result['predicted_price']:.2f}")
                if _kronos_result.get("expected_return") is not None:
                    st.markdown(f"Expected Return: {_kronos_result['expected_return']:.2f}%")
                if _kronos_result.get("max_drawdown") is not None:
                    st.markdown(f"Maximum Drawdown: {_kronos_result['max_drawdown']:.2f}%")
                if _kronos_result.get("volatility") is not None:
                    st.markdown(f"Volatility: {_kronos_result['volatility']:.2f}%")
            else:
                st.error(f"Failed to refresh forecast: {_kronos_result.get('error')}")
