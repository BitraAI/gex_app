# Order Flow

Live order-flow dashboard for the ATM (at-the-money) front expiration of
every ticker in the repo-root `ticker_list.json` (seeded by the app; the
most recent 20 tickers, newest first).

The tab is rendered by `scripts.flow.render_flow_frag`, which `app.py` calls
from the **Order Flow** tab of `render_tabs_frag`.

## Data flow at a glance

1. **`OptionStreamingService`** (`scripts/option_streaming_service.py`)
   subscribes over the Schwab stream to:
   - **LEVELONE_EQUITIES** for each tracked underlying (spot / Level 1), and
   - **LEVELONE_OPTIONS** for the ATM call and put of each ticker's front
     expiration.
2. Each option print is routed to **every** tracked flow whose stream symbol
   matches the contract's root, so tracking both `$SPX` and `SPY` (or
   `$RUT` + `IWM`) updates both rows from the same proxy ticks. Prints
   accumulate into bullish/bearish counters, per-expiration flows, and a
   rolling `print_history`.
3. **REST option chains** are fetched on a throttled cadence and run through
   `scripts.analytics.compute_analytics`, which computes the GEX walls and the
   OI + Volume levels. Results are cached per ticker in
   `_ticker_analytics_cache` (populated by `app_data.py`).
4. The grid reads all of the above from the service under a single lock per
   row (`get_ticker_snapshot`).

Index symbols (`SPX`, `RUT`, `NDX`) stream their spot through the ETF proxy
(`SPY`/`IWM`/`QQQ`) but quote their **own index option roots**
(`SPX`/`SPXW`, `RUT`/`RUTW`, `NDX`/`NDXP`), so option marks are index-level.
Index spot is refreshed over REST by `IndexSpotPoller` (every ~2 s) rather
than the equity stream.

## Columns

The grid renders **eight** visible columns, in this order:

| Column | Source | Meaning |
| --- | --- | --- |
| **Ticker** | — | Display symbol (index symbols kept as-is; streamed via their ETF proxy). |
| **Spot** | Level 1 equity stream, or REST quote polling for indices | Latest spot price. Colored when inside a stable GEX wall zone (see below). |
| **Expiration** | REST option chain | Front (nearest) expiration for the ticker, via `get_ticker_expiration()`. |
| **Support** | REST chain, GEX | Put wall — the strike **below spot** with the largest absolute `put_gex` (dealer gamma exposure = OI × gamma); falls back to the largest put OI, then the highest candidate strike. |
| **Resistance** | REST chain, GEX | Call wall — the strike **above spot** with the largest absolute `call_gex`; falls back to the largest call OI, then the highest candidate strike. |
| **Kronos Forecast** | `model/` Kronos predictor | Latest predicted close (last value of the forecast frame). Updated by the **🔄 All Kronos Forecasts** button (every ticker via `prediction_batch.run_batch()`) and automatically for a ticker when spot enters its stable call/put wall zone (via `model.prediction.generate_prediction()`). Empty until a forecast exists. |
| **OI + Vol Support** | REST chain (full recompute, ~300 s) | Highest-scoring **PUT-side** strike below spot: `Score(K) = OI_put(K) × 0.30 + Volume_put(K) × 0.70`, summed across the nearest 4 active expirations. |
| **OI + Vol Resistance** | REST chain (full recompute, ~300 s) | Same composite on the **CALL side** above spot (`oi_vol_resistance`). |

Support and Resistance both come from `_find_wall(strikes, spot, side)` in
`scripts/analytics.py`. Walls are computed from the nearest 4 active
expirations within ±20 strikes of ATM.

The OI + Vol levels are picked from strikes in the ATM-to-ATM+$20 price band
(calls) / ATM-$20-to-ATM band (puts), then the highest composite score wins.
`oi_vol_support` / `oi_vol_resistance` live on the per-ticker analytics
cache.

## Spot-cell zone coloring

The **Spot** cell is tinted only when the relevant wall has been *stable*
for `_WALL_STABLE_REFRESHES = 2` consecutive wall refreshes:

- **Green** — put wall stable and `put_wall < spot < put_wall + spacing/4`
  (spot just above support).
- **Red** — call wall stable and `call_wall - spacing/4 < spot < call_wall`
  (spot just below resistance).

The zone width is a quarter of the chain-derived strike spacing (falling
back to the price-bucket heuristic from `get_strike_spacing`). A wall that
just moved is treated as unconfirmed and does not color the cell.

## Kronos forecast zone

The same zones drive the **Kronos Forecast** column. When a ticker's spot is
inside its stable put or call wall range, `_maybe_update_kronos_on_zone()`
re-forecasts **only that ticker** through `model.prediction.generate_prediction()`:

| Setting | Value |
| --- | --- |
| Timeframe | `5m` |
| Lookback | `256` bars |
| Prediction length | `4` bars |
| Sample count | `1` |
| Temperature (`T`) | `1.0` |
| `top_p` | `0.9` |

`generate_prediction()` refreshes the ticker's parquet from Schwab before
reading it. The refresh fires immediately on zone entry and then at most once
per `_KRONOS_ZONE_MIN_INTERVAL` (60 s) while spot stays inside; leaving the
zone clears the state so the next entry triggers immediately. Results are
stored in `kronos_forecasts_cache` under both the raw (`$SPX`) and normalized
(`SPX`) keys. The trigger is skipped when `kronos_enabled` is off.

This trigger is the GEX-wall Telegram alert path: after a ticker's forecast is
refreshed, `_maybe_send_telegram_alerts(tickers)` evaluates the BUY CALL/PUT
conditions for that ticker and sends at most one alert per zone stay (see
`TELEGRAM.md`).

A second, independent alert path runs `_maybe_send_mtf_telegram_alerts()` on the
same fragment. It is throttled to one background scan every 5 minutes and
evaluates the 15m/1h/4h `gold_trading_signal()` for every ticker in
`ticker_list`; it does not depend on Kronos or GEX walls (see `TELEGRAM.md`).

## Refresh cadence

| What | When |
| --- | --- |
| Grid + market status | `@st.fragment(run_every=2)` on `render_flow_frag` — every 2 s. |
| Grid HTML | Re-rendered only when a hash of the row data changes; otherwise the cached markup in `_flow_styled` is reused to avoid flicker. |
| CSS injection | Once per session (`_flow_css_injected`). |
| Wall recompute | Hybrid: when spot moves ≥ half a strike, or at most every 180 s in quiet markets, with a 30 s hard floor per ticker. |
| Full analytics recompute | Every 300 s (`_WALL_FULL_RECOMPUTE_INTERVAL`). |
| Kronos forecast (all tickers) | On demand via **🔄 All Kronos Forecasts** (`prediction_batch.run_batch()`); no periodic timer. |
| Kronos forecast (zone) | When spot enters a stable call/put wall range: immediately on entry, then every `_KRONOS_ZONE_MIN_INTERVAL` (60 s) while it stays inside. Only that ticker is re-forecast. |
| MTF Telegram signal scan | Background worker launched at most once every 300 s (`MTF_SCAN_INTERVAL_SECS`) for every ticker in `ticker_list`; candle refreshes happen off the UI thread. |
| Dead-feed watchdog | If no option tick arrives for 60 s while the market is open, the feed is marked stale and reconnection is forced (`FLOW_WATCHDOG_STALE_SECONDS`). |

`update_flow_cache()` runs each tick to keep `flow_cache` and spot data
current; `maybe_refresh_walls()` schedules wall refreshes from the streaming
spot so Support/Resistance track the live price.

## Market status indicator

`render_market_status()` renders a colored dot on the header row every tick:

- **Green** — `is_market_open()` is true → "Market Open".
- **Orange** — otherwise → "Market Closed".

## Net-flow internals (computed, not displayed)

`get_ticker_net_flow()` still computes delta-weighted net flow from the 4
most active expirations with non-zero volume:

- Bullish = buying calls + selling puts; bearish = selling calls + buying
  puts.
- Each print is weighted by its own contract delta (live streamed `DELTA`,
  falling back to the front-expiry REST delta, then ±0.5).
- Returns net flow, bullish share (`bull / (bull + bear)`), rolling
  60-second bullish/bearish totals, and an institutional flag for any print
  ≥ $100k premium.

These values are **not rendered as grid columns** currently. The render
hash references them defensively (`.get(...)`) so older cached rows do not
break. The service also still tracks book-pressure, absorption, and
liquidity-flow internals; those feed the Unusual Trades / alert paths rather
than the grid.

## Key functions

- `scripts/flow.py`
  - `render_flow_frag()` — the 2 s fragment (status, watchdog, CSS, grid).
  - `render_atm_order_flow_grid()` — builds and caches the HTML table.
  - `render_market_status()` — open/closed indicator.
  - `render_flow_legend_and_style()` — one-time CSS injection.
  - `update_flow_cache()` — spot/flow refresh.
  - `maybe_refresh_walls()` / `_maybe_schedule_wall_refresh()` — hybrid cadence.
  - `_update_kronos_forecast()` — refreshes the cache via
    `model.prediction_batch.run_batch()` (same path as the
    **🔄 All Kronos Forecasts** button).
  - `_update_kronos_forecast_for_ticker()` — single-ticker forecast through
    `model.prediction.generate_prediction()`.
  - `_maybe_update_kronos_on_zone()` — when spot enters a stable call/put
    wall range, recomputes that ticker through
    `model.prediction.generate_prediction()` with 5m bars,
    `lookback=256`, `pred_len=4`, `sample_count=1`, `T=1.0`, `top_p=0.9`,
    which updates the **Kronos Forecast** column.
- `scripts/option_streaming_service.py`
  - `get_ticker_snapshot()` — one-lock snapshot used by each row.
  - `get_ticker_expiration()`, `get_ticker_spot()`,
    `get_ticker_quote_symbols()`.
  - `get_ticker_net_flow()` — net flow / flow ratio internals.
  - `get_unusual_prints()` — large prints and sweep detection.
- `scripts/analytics.py` — `compute_analytics()` and `_find_wall()`.
- `scripts/index_spot_poller.py` — REST spot polling for index symbols.
- `app.py` — `render_flow_frag()` in the **Order Flow** tab.
