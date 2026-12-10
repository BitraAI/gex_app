"""Kronos tab: forecast sampling controls and forecast results.

The controls (lookback, prediction length, temperature, top-p) and the
``🔄 Kronos Forecast`` button live here rather than in the Candlesticks tab;
the resulting forecast table and summary are rendered on the same tab.  The
button forecasts the selected ticker with these per-ticker settings;
``scripts/flow.py``'s **🔄 All Kronos Forecasts** button instead calls
``model.prediction_batch.run_batch()`` with its hard-coded 5m batch settings.
"""
import logging

import pandas as pd
import streamlit as st

from scripts.client import load_candle_cache
from scripts.flow import ensure_kronos_forecaster

logger = logging.getLogger(__name__)


def _render_kronos_controls(symbol: str, timeframe: str) -> None:
    """Render the Kronos sliders and the manual forecast refresh button."""
    s = st.session_state

    # Kronos Lookback, Prediction Length, Temperature, Top-p, and Refresh Forecast button on one line
    col1, col2, col3, col4, col5 = st.columns([1, 1, 1, 1, 1.2])
    with col1:
        # Kronos Lookback slider
        st.slider(
            "Kronos Lookback",
            min_value=128,
            max_value=512,
            value=400,
            step=8,
            key=f"kronos_lookback_{symbol}",
            help="Historical periods to use for predictions"
        )

    with col2:
        # Kronos Prediction Length slider
        st.slider(
            "Prediction Length",
            min_value=12,
            max_value=120,
            value=120,
            step=4,
            key=f"kronos_predlen_{symbol}",
            help="Predictions to generate"
        )

    with col3:
        # Temperature slider
        st.slider(
            "Temperature",
            min_value=0.7,
            max_value=1.5,
            value=1.0,
            step=0.05,
            key=f"kronos_temperature_{symbol}",
            help="Temperature: lower=more deterministic, higher=more creative"
        )

    with col4:
        # Top-p slider
        st.slider(
            "top_p",
            min_value=0.5,
            max_value=1.0,
            value=0.9,
            step=0.01,
            key=f"kronos_topp_{symbol}",
            help="Nucleus sampling: considers top 90% probability mass"
        )

    with col5:
        # Manual refresh button for Kronos forecast
        if st.button(
            "🔄 Kronos Forecast",
            help="Manually refresh Kronos forecast",
            key=f"refresh_kronos_forecast_{symbol}",
        ):
            try:
                import model.prediction as pred_mod

                current_ticker = symbol
                current_timeframe = timeframe
                lookback_value = s.get(f"kronos_lookback_{current_ticker}", 400)
                pred_len_value = s.get(f"kronos_predlen_{current_ticker}", 120)
                temperature_value = s.get(f"kronos_temperature_{current_ticker}", 1.0)
                top_p_value = s.get(f"kronos_topp_{current_ticker}", 0.9)

                # Reuse the single session-wide forecaster so we don't hold two
                # copies of the model in memory.
                predictor = ensure_kronos_forecaster()

                # Generate prediction with selected parameters
                logger.info(f"[Kronos] Generating Kronos forecast for {current_ticker} ({current_timeframe})")
                pred_df, formatted_df, expected_return, max_drawdown, volatility = pred_mod.generate_prediction(
                    current_ticker, current_timeframe, lookback_value, pred_len_value,
                    temperature=temperature_value, top_p=top_p_value,
                    predictor=predictor,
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

                # Store results in session state; they are rendered below the
                # controls on this tab.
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
                logger.error(f"[Kronos] Error: {e}", exc_info=True)


def _render_kronos_results(symbol: str, timeframe: str) -> None:
    """Render the forecast table and summary for the latest Kronos run."""
    s = st.session_state
    _kronos_result = s.get(f"kronos_result_{symbol}")
    if not _kronos_result:
        return

    if _kronos_result.get("ok"):
        st.success(
            f"Kronos forecast refreshed for "
            f"{_kronos_result.get('ticker', symbol)} "
            f"({_kronos_result.get('timeframe', timeframe)})!"
        )
        # Prepare forecast display
        styled_df = None
        if _kronos_result.get("formatted") is not None:
            _kronos_display = _kronos_result["formatted"].copy()
            _ohlc_cols = [c for c in ("open", "high", "low", "close") if c in _kronos_display.columns]
            if _ohlc_cols:
                _kronos_display[_ohlc_cols] = _kronos_display[_ohlc_cols].round(2)
            if "volume" in _kronos_display.columns:
                _kronos_display["volume"] = _kronos_display["volume"].round(0)
            current_price = _kronos_result.get("current_price")
            fmt = {}
            for col in ("open", "high", "low", "close"):
                if col in _kronos_display.columns:
                    fmt[col] = "{:.2f}"
            if "volume" in _kronos_display.columns:
                fmt["volume"] = "{:.0f}"
            if "close" in _kronos_display.columns and current_price is not None:
                def _color_close(v):
                    if pd.isna(v):
                        return ""
                    try:
                        return "background-color:#90EE90;" if float(v) > float(current_price) else "background-color:#FFB6C1;"
                    except Exception:
                        return ""
                styled_df = _kronos_display.style.map(_color_close, subset=["close"]).format(fmt)
            else:
                styled_df = _kronos_display.style.format(fmt)
        # Layout: forecast table left, summary right
        cols = st.columns([4, 1])
        with cols[0]:
            if styled_df is not None:
                st.dataframe(styled_df, hide_index=True, use_container_width=True)
        with cols[1]:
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


@st.fragment
def render_kronos_frag() -> None:
    """Render the Kronos tab (controls + forecast results)."""
    s = st.session_state
    if not s.get("client"):
        st.info("Initialize authentication to load data")
        return

    symbol = s.get("symbol", "SPY")
    timeframe = s.get("candle_timeframe", "5m")

    st.markdown(
        '<h2 style="margin:0 0 10px 0;font-size:1.5rem;">Kronos Forecast</h2>',
        unsafe_allow_html=True,
    )
    st.caption(f"{symbol} · {timeframe} timeframe (selected on the Candlesticks tab)")

    _render_kronos_controls(symbol, timeframe)
    _render_kronos_results(symbol, timeframe)
