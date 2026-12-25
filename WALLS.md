# Walls

Live order-flow dashboard for the ATM (at-the-money) front expiration of
every ticker in the repo-root `ticker_list.json` (seeded by the app; the
most recent 20 tickers, newest first).

The tab is rendered by `scripts.flow.render_flow_frag`, which `app.py` calls
from the **Walls** tab of `render_tabs_frag`.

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
| **GEX Support** | REST chain, GEX | Put wall — the strike **below spot** with the largest absolute `put_gex` (dealer gamma exposure = OI × gamma); falls back to the largest put OI, then the highest candidate strike. |
| **GEX Resistance** | REST chain, GEX | Call wall — the strike **above spot** with the largest absolute `call_gex`; falls back to the largest call OI, then the highest candidate strike. |
| **OI + Vol Support** | REST chain (full recompute, ~300 s) | Highest-scoring **PUT-side** strike below spot: `Score(K) = OI_put(K) × 0.60 + Volume_put(K) × 0.40`, summed across the nearest 4 active expirations. |
| **OI + Vol Resistance** | REST chain (full recompute, ~300 s) | Same composite on the **CALL side** above spot (`oi_vol_resistance`). |
| **MTF_Signal** | 15m + 4h candle caches (`scripts/walls.py`) | Multi-timeframe `BUY` / `SELL` / blank signal: 4h close vs EMA 200 trend, 15m ADX > 20 with RSI > 55 / < 45 momentum, and 15m close breaking the prior 20-bar high/low. Cached per ticker for 60 s (`_GOLD_SIGNAL_REFRESH_SECS`). |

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

> **Note:** GEX Walls can be stale by afternoon. Walls are recomputed on a
> throttled refresh cadence and rely on REST option-chain snapshots. During
> low-liquidity periods or after market moves, the displayed Support/Resistance
> may lag the live market. Refresh the tab or wait for the next automatic
> recompute for the most accurate levels.

## MTF Signal

The `MTF_Signal` column is computed by
`gold_trading_signal(df_15m, df_1h, df_4h)` in `scripts/walls.py`:

- **BUY** — 4h close above EMA 200, 15m ADX > 20 and RSI > 55, and the
  latest 15m close breaks the prior 20-bar high.
- **SELL** — 4h close below EMA 200, 15m ADX > 20 and RSI < 45, and the
  latest 15m close breaks the prior 20-bar low.

`df_1h` is accepted for signature compatibility but not used.  The 15m frame
computes `rsi` + `adx`, and the 4h frame computes `ema_200` (falling back to
the daily EMA 200 when the 4h cache has fewer than ~200 bars).  Frames are
read from the shared Parquet cache and refreshed with `fetch_candles_smart()`
when stale and a client is available.  `_get_gold_signal()` caches each
ticker's result for 60 s; BUY cells are tinted green and SELL cells red.

The same `gold_trading_signal()` and frame-loading helpers are imported by
`scripts/telegram_alerts.py`, so the Telegram MTF alerts evaluate the exact
same logic as the grid.

## Telegram alerts

`_maybe_send_mtf_telegram_alerts()` runs on the same fragment. It is
throttled to one background scan every 5 minutes and evaluates two rule sets
for every ticker in `ticker_list` (independent of Kronos):

- **GEX wall-zone alerts** — spot within `strike_spacing / 4` of the Put or
  Call wall, gated by 1m RSI: `RSI < 30` for BUY CALL, `RSI > 70` for BUY PUT.
  Sent under the **GEX Wall Alerts** header.
- **MTF signal alerts** — 15m/4h `gold_trading_signal()`.  Sent under the
  **MTF Signal Alerts** header.

See `TELEGRAM.md` for the exact conditions and message format.

## Refresh cadence

| What | When |
| --- | --- |
| Grid + market status | `@st.fragment(run_every=2)` on `render_flow_frag` — every 2 s. |
| Grid HTML | Re-rendered only when a hash of the row data changes; otherwise the cached markup in `_flow_styled` is reused to avoid flicker. |
| CSS injection | Once per session (`_flow_css_injected`). |
| Wall recompute | Hybrid: when spot moves ≥ half a strike, or at most every 180 s in quiet markets, with a 30 s hard floor per ticker. |
| Full analytics recompute | Every 300 s (`_WALL_FULL_RECOMPUTE_INTERVAL`). |
| `MTF_Signal` column | Per-ticker result cached for 60 s (`_GOLD_SIGNAL_REFRESH_SECS`); stale 15m/4h caches refresh through `fetch_candles_smart()` when a client is available. |
| MTF + wall-zone Telegram scan | Background worker launched at most once every 300 s (`MTF_SCAN_INTERVAL_SECS`) for every ticker in `ticker_list`; candle refreshes happen off the UI thread. |
| Dead-feed watchdog | If no option tick arrives for 60 s while the market is open, the feed is marked stale and reconnection is forced (`FLOW_WATCHDOG_STALE_SECONDS`). |

`update_flow_cache()` runs each tick to keep `flow_cache` and spot data
current; `maybe_refresh_walls()` schedules wall refreshes from the streaming
spot so Support/Resistance track the live price.

## Market status indicator

`render_market_status()` renders a colored dot on the header row every tick:

- **Green** — `is_market_open()` is true → "Market Open".
- **Orange** — otherwise → "Market Closed".

## Net-flow internals

The service tracks book-pressure, absorption, and liquidity-flow internals;
those feed the Unusual Trades / alert paths rather than the grid.

## Key functions

- `scripts/walls.py`
  - `render_flow_frag()` — the 2 s fragment (status, watchdog, CSS, grid).
  - `render_atm_order_flow_grid()` — builds and caches the HTML table.
  - `render_market_status()` — open/closed indicator.
  - `render_flow_legend_and_style()` — one-time CSS injection.
  - `update_flow_cache()` — spot/flow refresh.
  - `maybe_refresh_walls()` / `_maybe_schedule_wall_refresh()` — hybrid cadence.
  - `ensure_kronos_forecaster()` — lazy session-wide forecaster used by the
    Kronos tab.
  - `gold_trading_signal()` / `_prepare_signal_frame()` / `_load_signal_frame()`
    — multi-timeframe BUY/SELL signal logic shared with Telegram MTF alerts.
  - `_get_gold_signal()` — 60 s per-ticker cache wrapper used by the grid;
    `_compute_gold_signal()` evaluates one ticker and `_data_symbol()` maps
    index tickers to their `$` cache symbol.
- `scripts/option_streaming_service.py`
  - `get_ticker_snapshot()` — one-lock snapshot used by each row.
  - `get_ticker_expiration()`, `get_ticker_spot()`,
    `get_ticker_quote_symbols()`.
  - `get_unusual_prints()` — large prints and sweep detection.
- `scripts/analytics.py` — `compute_analytics()` and `_find_wall()`.
- `scripts/index_spot_poller.py` — REST spot polling for index symbols.
- `app.py` — `render_flow_frag()` in the **Walls** tab.
