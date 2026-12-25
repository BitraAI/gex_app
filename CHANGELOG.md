# Changelog

## [Unreleased]

### Removed
- **Exponential Envelopes indicator** and its supporting calculations (`_exponential_envelopes`), indicator option/default entry, chart series, and documentation.
- **Half Trend indicator** and its supporting calculation (`_half_trend`), indicator option, chart branch/series, landing copy, and documentation.
- **GEX Wall Telegram alerts** and their supporting calculations (wall trigger conditions, shifted wall-strike marks, alert state and Kronos suffix). **MTF Signal Alerts** remain.
- **Upside Probability** and **Volatility Amplification** metrics/columns: removed from the Order Flow grid, the candlestick header, `KronosPredictor.get_forecast_summary()`, and the documentation.
- **Background candle refresher** (`scripts/candle_refresh_service.py`): removed; parquet caches now refresh on read in `model/prediction.py` / `model/prediction_batch.py` and on demand in the Candlesticks tab.
- **`kronos_params` session default** and the stale `_KRONOS_UPDATE_INTERVAL` 5-minute auto-refresh: forecasts now run on demand from the Kronos tab (or `model/prediction_batch.py` CLI).
- **Kronos Forecast column and manual Order Flow button**: removed the Order Flow grid column, its supporting per-ticker/zone auto-forecast calculations, and the **🔄 All Kronos Forecasts** button with its batch/cache helpers (`_maybe_update_kronos_on_zone`, `_update_kronos_forecast_for_ticker`, the per-row on-demand forecast, `_update_kronos_forecast`, `_run_kronos_batch`, `_store_kronos_forecasts`) plus the Order Flow `kronos_enabled` / lookback / pred_len session defaults from `scripts/flow.py`. The Kronos tab and its own **🔄 Kronos Forecast** button remain.
- **`1M` (monthly) timeframe**: removed from the Candlesticks selector, the shared `TIMEFRAMES` map, the MCP `get_candles` tool, and Kronos timeframe spacing.

### Added
- **Call vs Put Premium chart**: new Market Structure radio option rendered with `streamlit-lightweight-charts-v5`, plotting the ATM call and put option premium from each contract's 5m bars (`close × volume × 100`, shown in $K) over the latest regular session (09:30–16:00 ET). Resolves the ATM strike for the selected expiration (or front expiration), uses the chain contract `symbol` (now included in parsed option entries), and falls back to constructing the OCC symbol from the chain root/expiration/strike (`scripts/app_views.py`, `scripts/charts.py`).
- **GEX wall-zone Telegram alerts**: the 5-minute Telegram scan also fires when live spot is within `spacing / 4` of a GEX wall and 1m RSI confirms direction — `put_wall < spot < put_wall + spacing/4` or `call_wall < spot < call_wall + spacing/4` with 1m `RSI < 30` → `BUY CALL` at the `ATM strike` @ call mark; `put_wall > spot > put_wall - spacing/4` or `call_wall > spot > call_wall - spacing/4` with 1m `RSI > 70` → `BUY PUT` at the `ATM strike` @ put mark. Dedup is per ticker/signal with a data-gap guard, sent under the **GEX Wall Alerts** header (`scripts/telegram_alerts.py`, `scripts/walls.py:get_strike_increment`, `MTF_FRAME_INDICATORS["1m"]`).
- **Andean Squeeze indicator** - momentum indicator combining Andean Oscillator with Squeeze detection
- Documentation for the Andean Squeeze indicator in CANDLESTICS.md
- **Kronos batch forecasting** (`model/prediction_batch.py`): `run_batch()` refreshes every tracked ticker's 5m parquet and returns `{"forecast_df", "forecast_summary"}` entries for CLI batch forecasts (`python model/prediction_batch.py`).
- **`gold_trading_signal` Order Flow column**: the multi-timeframe BUY/SELL signal logic (`gold_trading_signal()`, `_prepare_signal_frame()`, `_load_signal_frame()` and helpers) moved from `scripts/telegram_alerts.py` to `scripts/flow.py`; the Order Flow grid column and Telegram MTF alerts share it. BUY/SELL cells are tinted green/red and cached per ticker for 60 s.
- **Multi-timeframe Telegram signal alerts**: every 5 minutes during market hours, every ticker in `ticker_list` is evaluated on 15m ADX/RSI momentum, 4h close vs EMA 200 trend, and a 20-bar 15m breakout (`gold_trading_signal()`). BUY/SELL alerts are deduplicated per ticker and sent on a background worker thread under a separate **MTF Signal Alerts** message (`scripts/telegram_alerts.py`, `_maybe_send_mtf_telegram_alerts()` in `scripts/flow.py`).
- **Refresh-before-read candles**: `prediction.py` / `prediction_batch.py` call `fetch_candles_smart` immediately before reading `candles/*.parquet`; `$`/non-`$` aliases resolve to the newest file.
- **`sample_count` parameter** on `generate_prediction()` and `forecast_dataframe()`.
- **ADX indicator** on the Candlesticks tab: 14-period Average Directional Index computed from high/low/close, rendered in the oscillator pane with a dashed 25 trend-strength threshold.
- **Trend Reversal indicator** on the Candlesticks tab: ThinkScript UpDn indicator (`calculate_updn`, amplitude 3) with a green/red trend-colored line and up/down arrow markers at confirmed reversal signals (`upSig`/`dnSig`).
- **Pivot Signals indicator** on the Candlesticks tab: bull/bear WMA envelopes with rising/falling color coding and Buy/Sell arrow markers at pivot breakouts (`calculate_pivot_trend`, `pivotLength=2`, `length=50`).

### Changed
- **Liquidity Flow** threshold now dynamic: `max(25, 3% of avg book depth)` instead of static 25 contracts
- **Absorption** now uses delta-weighted volume (same as Flow Ratio) instead of raw volume
- **Absorption** denominator smoothed: `vol_60 / (spot_path + 0.05)` for smoother transitions
- **GEX Formula**: Fixed to use `(spot/100)^2` instead of `spot^2` for correct scaling
- **VEX Formula**: Fixed to use `(spot/100)^2` for spot normalization (consistent with GEX)
- **CEX Formula**: Fixed sign convention - CALL positive, PUT negative (matches GEX/VEX)
- **Dealer Position**: Now includes strength indicator (Strong/Moderate/Weak)
- Updated conviction score liquidity flow threshold from 2% to 3%
- **Indicator options** in `app_candlesticks.py` - added "Andean Squeeze" to the indicator multiselect dropdown
- **Kronos defaults**: per-ticker Kronos tab lookback 400 bars / prediction length 120 bars; batch forecasts use 5m, 256-bar lookback, 4 bars, 1 sample.
- **Candle cache writes**: `save_candle_cache` now writes to a temp file and atomically replaces the parquet (preserving permissions); `_merge_and_save` skips the rewrite when the merged frame is unchanged.
- **Timeframes**: removed `233t`; renamed `1w` to `W` and `1d` to `1D`; the MCP `get_candles` tool accepts `1m` through `W`.

### Improved
- **Call/Put Walls**: 
  - Use weighted average of top 3 walls by GEX magnitude (threshold removed, always takes top 3)
  - Check absolute GEX magnitude, not just positive
  - Wall strength now shows sum of top 3 GEX (displayed in $XM format)
  - VEX and CEX-specific walls provide additional IV sensitivity and time decay analysis
- **Gamma Flip**: Now uses linear interpolation between strikes for precise flip point
- **Expected Pin**: Now uses GEX-based strength weighting
- Liquidity Flow now shows bid/ask flows separately
- Side-aware warnings: Underlines red when ask liquidity drains on bullish trend (bearish signal)
- Improved color coding for Liquidity Flow magnitude levels
- **Indicator documentation** - added comprehensive descriptions for all candlestick indicators with formula, color logic, and usage guidance

### Removed
- Flow Ratio (Raw) and Flow Vol (raw) columns from Order Flow grid (per user preference for delta-weighted metrics only)
- `get_ticker_flow_metrics_raw_60s()` raw flow column display from Order Flow grid (metrics still available via `get_ticker_flow_metrics_raw_60s()` method)

### Fixed
- **Critical**: `compute_totals` in `calculations.py:72-74` - now handles empty data and missing fields with safe defaults
- **Critical**: `calculate_cex` market close time in `calculations.py:58` - now accounts for after-hours/early closes via `is_market_open()`
- **Critical**: Wall threshold in `analytics.py:100-102` - uses safe `get()` accessors for GEX fields
- **High**: Unknown direction handling in `option_streaming_service.py:1789-1816` - improved comments for even split logic
- **High**: Strategy alert diagnostics in `flow.py:1088-1118` - enhanced logging for SSVI/iv_skew fallback
- **High**: Liquidity flow robustness in `streaming_service.py:195-241` - handles empty depth and invalid data gracefully

### Cleaned
- Removed duplicate `_compute_for_symbol` from `flow.py` (now uses `chain_parser.compute_analytics_for_symbol`)
- Removed unused imports in `flow.py`, `app_extras.py`, `app_data.py`, `app_signals.py`
- Reduced `iv_skew_history` cache from 900 to 300 entries in `app_candlesticks.py` and `app_data.py`
- Centralized chain parsing via `chain_parser.fetch_and_parse_chain` in `flow.py`
- Removed duplicate ETF fallback logic in `flow.py` and `app_data.py`
- Removed ETF fallback from `flow._compute_walls_for_symbol` (now uses `chain_parser`)
- Removed `fetch_option_chain` and `compute_analytics` imports from `flow.py` (now uses `chain_parser` versions)
- Removed `get_next_earnings_date` import from `app_extras.py` and `app_signals.py` (imported locally where needed)
- Removed `fetch_candles_smart`, `fetch_price_history_daily`, `save_candle_cache` imports from `app_data.py` (imported locally where needed)
- Added `INDEX_QUOTE_MAP` import back to `flow.py` (required for streaming initialization)
- Added `is_market_open()` wrapper to `_utils.py` (fixes after-hours market close time handling)
- Removed global `get_next_earnings_date` import from `app_extras.py` and `app_signals.py`, added local imports where needed
- Removed global imports for `fetch_candles_smart`, `fetch_price_history_daily`, `save_candle_cache` from `app_data.py`, added local imports where needed
- Fixed ETF fallback logic in `app_data.py` to use `etf_analytics` when fallback chain is used
- Updated architecture documentation in README.md to include chart_component.py and its role in rendering custom indicators
- Updated CANDLESTICS.md with comprehensive indicator descriptions
- Updated FLOW.md to reference chart_component.py in the file reference section
- Removed dead candle-indicator columns computed on every Candlesticks tick in `app_candlesticks.py` (the chart computes its own indicators in `chart_component.build_init_data`)
- Removed unused `_ABSORPTION_MIN_*` constants, `_SIDE_DOC`, and unused locals/tuple-unpack names across `option_streaming_service.py`, `orders.py`, `flow.py`, `signals.py`, `calculations.py`, and `app_extras.py`
- MTF signal scan now computes only the indicators each timeframe reads (15m: ADX/RSI, 4h/daily: EMA200), skipping the expensive ADX on the 4h/daily frames

### Added
- **Upside Probability** column to Order Flow grid: confidence metric from Kronos forecast
- **Volatility Amplification** column to Order Flow grid: probability that predicted volatility exceeds historical volatility
- **Manual Kronos Forecast Refresh** button in Order Flow grid: users can manually trigger forecast updates
- **Default Forecast Summary** fallback mechanism: ensures values display when forecast is None
- **Default index reset** in `_update_kronos_forecast()` to fix forecast generation errors
- **Updated documentation** in FLOW.md for Upside Probability, Volatility Amplification, and manual refresh functionality

### Fixed
- **Forecast generation error** in `flow.py:785`: added `.reset_index(drop=True)` to fix "single positional indexer is out-of-bounds" error
- **Upside Probability and Volatility Amplification display** now working with actual forecast values (54.3% and 100.0% for SPY test)
- **Kronos forecast parameters**: 5 independent sample paths, 120-step prediction (30 minutes), 240-bar lookback (2 hours), 5-minute timeframe
- **Manual refresh button** now properly calling `_update_kronos_forecast()` function

### Changed
- **Removed columns** from Order Flow grid: "Kronos Forecast", "Net Flow", "Flow Ratio" (replaced with Upside Probability and Volatility Amplification)
- **Kronos forecast update frequency**: now 5 minutes (previously hourly) during market hours
- **Historical data source**: 5m parquet files for Kronos forecast (primary), with 1m and 1d fallback
- **Forecast parameters**: prediction length 120 bars, sample count 5, temperature 1.0, top_p 0.9
- **Order Flow Grid docstring** updated to reflect manual refresh button and new columns
- **_update_kronos_forecast() docstring** updated with forecast parameters and data sources

### Fixed
- **Per-ticker forecast display**: All symbols now show their own Upside Probability and Volatility Amplification values instead of the same values for all tickers
- **Forecast cache structure**: Updated to use `session_state['kronos_forecasts_cache'][ticker]` to store per-ticker forecasts
- **Grid forecast reading**: Updated to read forecast from cache per ticker instead of single global forecast
- **Kronos sampling**: Now generates 5 independent sample paths for each ticker (previously only 1)

### Fixed
- **Manual refresh button**: Now checks if Kronos forecast is enabled in session state before calling update
- **Forecast logging**: Updated to log from `forecast_summary` instead of `forecast_conf` to avoid missing data
- **Grid forecast debugging**: Added detailed logging to track cache keys and forecast summary values for each ticker

### Changed
- **Manual refresh button**: Now allows refresh anytime (not just during market hours), shows error if Kronos forecast is disabled
- **Auto-update scheduling**: Removed auto-update from schedule loop; forecast now only updates automatically when `is_market_open()` is true and interval elapsed
- **After-hours handling**: Added logging when forecasts are updated outside market hours
