# Candlesticks Chart

Live OHLCV candlestick chart for the current symbol, with optional technical
indicators and a real-time WebSocket stream merged into the latest bar.

## Access

The chart lives in the **Candlesticks** tab of the main app (`app.py` →
`render_candlesticks_frag`), which is one of the tabs in the main tab row (alongside
Market Structure, Positioning, Volatility, Heatmaps, Trade Signals, and the
Order Flow tab). It is shown after a ticker is loaded (Refresh on the main
page).

Refreshing a ticker here is also what **starts the WebSocket streaming** for
the whole app — equity `StreamingService` and the ATM option
`AtmOptionVolumeService` are both kicked off inside `render_candlesticks_frag` via
`ensure_atm_streaming`.

## Controls

- **Timeframe** (`st.selectbox`): `1m, 2m, 5m, 15m, 30m, 1h, 4h, 1D, W`.
- **Indicators** (`st.multiselect`, default `Andean Squeeze`, `Pivot Signals`, `Trend Reversal`): `SMA 20`, `SMA 50`, `EMA 20`, `EMA 50`, `EMA 200`, `RSI`, `Supertrend`, `ADX`, `Volume Profile`, `VWAP`, `Trend Reversal`, `Pivot Signals`, `Volume`, `Andean Squeeze`.

The Kronos sampling controls (lookback, prediction length, temperature,
top-p) and the **🔄 Kronos Forecast** button/results live on the separate
**Kronos** tab (`scripts/app_kronos.py`), not in this tab. The selected
Timeframe here is still what the Kronos tab forecasts against.

### Indicator Descriptions

| Indicator | Description |
|-----------|-------------|
| **SMA 20/50** | Simple Moving Average (20/50-period) - smooths price data to identify trend direction |
| **EMA 20/50/200** | Exponential Moving Average (20/50/200-period) - weighted more heavily toward recent prices |
| **Volume Profile** | Visual representation of volume traded at each price level (VPVR) - shows point of control (POC), value area, and day range |
| **VWAP** | Volume-Weighted Average Price - benchmark for average trading price, anchored at 09:30 ET session open |
| **Trend Reversal** | ThinkScript UpDn trend line (green in uptrends, red in downtrends) with up/down arrow markers at confirmed trend reversals (`upSig` / `dnSig`) |
| **Pivot Signals** | Bullish/bearish WMA envelopes (green rising, red falling) with Buy/Sell arrow markers when price breaks the prior pivot |
| **ADX** | Average Directional Index (14-period) - measures trend strength; values above 25 indicate a trending market |
| **Volume** | OHLCV candlesticks with buy/sell volume split - shows aggregated trading pressure |
| **Andean Squeeze** | Momentum indicator combining Andean Oscillator with Squeeze detection - identifies volatility expansion opportunities |

The chart itself is rendered by `chart_component.render_chart` (Lightweight
Charts HTML/JS). See `README.md` for the interactive pan/zoom and Y-range
persistence behavior across streaming re-renders.

## Live flow chips

The `Candlesticks` **title row** (rendered by `render_candlesticks_frag`
in place of the plain subheader) shows live ATM `Flow Ratio` /
`Net Flow Δ (60s)` chips right-aligned next to the tab title. The row is
a single dynamic element at the **top of the fragment**, far from the
constant chart host (whose `st.html` DOM persists at its originally
mounted position), so it holds its place identically on refresh and on
tab clicks. Values come from
`AtmOptionVolumeService.get_ticker_executed_net60` (Net Flow Δ — the
**delta-weighted** executed net, trailing-60 s change in
`delta_buy − delta_sell`; the per-print weight is each traded contract's own
streamed `DELTA` — ±0.5 static fallback) and `get_ticker_flow_metrics_60s` (Flow Ratio — the
delta-weighted bullish share of delta exposure), the same values the
**Order Flow** grid's Net Flow / Flow Ratio columns show. Coloring matches the shared thresholds in
`_constants.py`: Net Flow green > 0, red < 0, orange at 0; Flow Ratio green above
`FLOW_RATIO_GREEN_THRESHOLD` (0.8), red below
`FLOW_RATIO_RED_THRESHOLD` (0.2), amber between. Both chips show an em
dash until the option stream produces flow in the window.

## Data pipeline

```
Schwab REST (candle history)            Schwab WebSocket (StreamingService)
        │                                      │
        ▼                                      ▼
fetch_candles_smart / refresh_candles   LEVELONE_EQUITY (trades + quotes)
        │                              + NASDAQ/NYSE Level 2 books
        ▼                                      │
load_candle_cache (parquet)                    ▼
 historical_df  ──tail(500)──► chart_df   StreamingService._aggregate_tick
 (datetime, OHLCV)                         1-second OHLCV bars w/ buy_vol/sell_vol
        │                                      │
        │                                      ▼
        │                              streaming_service.get_candles()
        │                                      │  (floored to TF bucket)
        │                                      ▼
        └────────── merge ──────────► chart_df (last bar live-updated)
                                              │
                                              ▼
                                   chart_component.render_chart(...)
```

### Historical candles

- Loaded from an on-disk parquet cache via `load_candle_cache(symbol,
  timeframe)`; refreshed through `refresh_candles` (`scripts/app_data.py`) only
  when stale (intraday: when the last cached bar is older than ~2 timeframe
  buckets, floored at 60s; daily/weekly/monthly: older than 10 minutes). This
  keeps the 1-second chart fragment from hammering the REST API.
- Writes go through `save_candle_cache`: merge by `datetime`, dedupe keeping
  the newest row, then atomically swap a temp file into place so readers never
  see a half-written parquet. When the API returns no new bars, the rewrite is
  skipped entirely.
- Chart uses the last 500 bars (`tail(500)`), de-duplicated by `datetime`.
- If the chosen timeframe has no cache, it falls back to the `1D` cache so the
  chart still renders.

### Live streaming merge

- `ensure_atm_streaming(stream_symbol)` starts the equity WebSocket and
  registers the ATM option service. Index symbols are remapped to their ETF
  proxy (`SPX→SPY`, `RUT→IWM`, `NDX→QQQ`) for the equity subscription.
- The equity `StreamingService` aggregates ticks into 1-second OHLCV bars
  (with `buy_vol`/`sell_vol` split by trade direction). `get_candles()` returns
  those bars.
- Each 1-second streaming bucket is **floored to the selected timeframe
  boundary** (e.g. on a 5m chart, all ticks between 10:30 and 10:35 land in the
  10:30 bar). The streaming bars are grouped/summed to that boundary and merged
  into `chart_df`.
- **Only the rightmost (current) bar is live-updated** on every fragment tick.
  All historical bars keep their original OHLC. Daily/weekly/monthly charts
  floor live ticks to the America/New_York day boundary so today's bar keeps
  updating.
- Streaming is merged **only when the streamed symbol matches the chart symbol
  exactly** (no proxy remapping), to avoid mixing the different price scales of
  an index and its ETF proxy.

### Spot / ATM option service

- Every ~2s (on each `run_every=2` fragment tick), `render_candlesticks_frag` refreshes spots for all `ticker_list`
  tickers via `fetch_quotes` and pushes them to `atm_svc.update_ticker_spot`,
  which keeps the ATM option subscription aligned to the live underlying.
- The same `StreamClient` connection is shared between the equity stream and
  the ATM option `AtmOptionVolumeService` (no second WebSocket).

## Files

| File | Role |
| --- | --- |
| `app.py` | `render_candlesticks_frag`, `ensure_atm_streaming`, `TIMEFRAMES`, candle merge logic. |
| `chart_component.py` | `render_chart` — Lightweight Charts HTML/JS component + indicators. |
| `streaming_service.py` | `StreamingService` — equity WebSocket, 1s OHLCV aggregation, buy/sell split. |
| `option_streaming_service.py` | `AtmOptionVolumeService` — ATM option flow (shares the StreamClient). |
| `app_data.py` | `refresh_candles` — per-chart staleness gate around `fetch_candles_smart`. |
| `client.py` | `fetch_candles_smart`, `load_candle_cache`, `save_candle_cache` (atomic temp-file replace, skips identical rewrites), `TIMEFRAMES`, `fetch_quotes`. |

## Indicators

### Andean Squeeze

A momentum indicator combining the Andean Oscillator with Squeeze detection to identify volatility expansion opportunities.

### Trend Reversal

ThinkScript UpDn Trend Indicator (`calculate_updn(amplitude=3)` in
`scripts/charts.py`), computed from bar high/low/close. It maintains persistent
`trend` / `nextTrend`, `maxLowPrice`, `minHighPrice`, `up`, and `dn` state over
rolling amplitude windows and plots `UpDn` as a per-bar colored line:

- **Green** (`#26a69a`) while `trend == 0` (uptrend)
- **Red** (`#ef5350`) while `trend == 1` (downtrend)
- **Up arrow** (`belowBar`, green) where an uptrend reversal is confirmed (`upSig`)
- **Down arrow** (`aboveBar`, red) where a downtrend reversal is confirmed (`dnSig`)

The indicator uses the same main price pane as the candlesticks.

### Pivot Signals

Pivot Trend indicator (`calculate_pivot_trend(pivotLength=2, length=50)`
in `scripts/charts.py`), computed from bar high/low/open/close. It tracks the
latest pivot resistance and support internally, flips a persistent trend state
when close breaks the previous pivot level, and renders:

- **Bull / Bear WMA envelopes** (`pivot_bull_wma` / `pivot_bear_wma`): weighted
  moving averages of the bull/bear raw envelopes, colored green (`#26a69a`)
  when rising and red (`#ef5350`) when falling.
- **Buy / Sell arrows**: green up arrow below the bar when a bullish pivot
  breakout starts (`buySignal`), red down arrow above the bar when a bearish
  pivot breakdown starts (`sellSignal`).

The indicator uses the same main price pane as the candlesticks.

### ADX

Average Directional Index computed with `pandas_ta_classic.adx` from the bar
high/low/close (14-period). It renders as a line in the oscillator pane on a
0-100 scale, with a dashed reference line at 25 marking the conventional
trend-strength threshold.

## Notes / limitations

- The chart tab renders inside a 1-second fragment, so live ticks update the
  current bar without a full rerun.
- Streaming requires the ticker to have been Refreshed on the main page; if the
  service isn't running, the chart falls back to the historical cache only.
- `buy_vol`/`sell_vol` from the equity stream are merged alongside OHLCV; the
  ATM option flow (separate pipeline) is surfaced on the **Order Flow** tab.
