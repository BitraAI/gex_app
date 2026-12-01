# Order Flow

Live bullish / bearish order-flow dashboard for the ATM (at-the-money) front
expiration of every ticker in `~/.local/share/gex_app/ticker_history.json`.

## What it shows

A Streamlit HTML table (`flow.render_atm_order_flow_grid`) with one row per
    tracked ticker:

| Column | Source | Meaning |
| --- | --- | --- |
| **Ticker** | — | Display symbol (index symbols like `SPX` kept as-is; streamed via ETF proxy `SPY`/`IWM`/`QQQ`). |
| **Spot** | **Level 1** (equity stream) or REST pre-fetch | Latest spot price. |
| **Expiration** | REST option chain | Front (nearest) expiration for the row's ticker, from `atm_svc.get_ticker_expiration()`. |
| **Call Price** | REST option marks (~2 s) | CALL mark at the **put-wall (support) strike** — what the call is worth at the support level. Falls back to the ATM call mark until the wall prices are computed. Refreshed every ~2 s by a batched `fetch_quotes` of the ATM / wall-strike OCC symbols (see **Call/Put Price refresh**), so the column stays live instead of only moving on the throttled analytics recompute (30–180 s). Index symbols (SPX/RUT/NDX) quote their **own index-option root** (`SPX`/`SPXW`, `RUT`/`RUTW`, `NDX`/`NDXP`), so the marks are index-level, not the ETF-proxy (SPY/IWM/QQQ) strikes. |
| **Put Price** | REST option marks (~2 s) | PUT mark at the **call-wall (resistance) strike** — what the put is worth at the resistance level. Falls back to the ATM put mark until the wall prices are computed. Same ~2 s refresh and index-option-root rule as Call Price. |
| **Support** | REST option chain (GEX) | Put wall value — the strike below spot with the highest `put_gex` (dealer gamma exposure, OI × gamma; not raw OI). See **Wall (support/resistance) refresh cadence**. |
| **Resistance** | REST option chain (GEX) | Call wall value — the strike above spot with the highest `call_gex` (dealer gamma exposure, OI × gamma; not raw OI). See **Wall (support/resistance) refresh cadence**. |
| **Net Flow** | **Level 1** (ATM option trades, delta-weighted by each trade's own contract delta) | Net executed **delta-weighted** flow over the trailing 60 s: `net_60 = exec_history[-1][1] − exec_history[0][1]`, i.e. the change in `delta_buy − delta_sell` over the trailing 60 s window, from the ATM call/put only (`get_ticker_executed_net60`; same source as the grid Net Flow cell). Each ATM trade is weighted by **its own contract's delta** (call Δ > 0, put Δ < 0): the contract's live streamed `DELTA` (LEVELONE_OPTIONS carries it per contract), falling back to the REST chain ATM delta of the trade's own expiration (`set_ticker_atm_deltas` / `set_ticker_atm_deltas2`), then the static ±0.5 — so the column reports `net_delta = delta_buy − delta_sell` rather than raw contracts (with fallback ±0.5 weighting values ≈ half the raw contract counts). Bullish side = buying calls + selling puts; bearish = selling calls + buying puts. Each trade print is routed to **every** tracked flow whose stream symbol matches the option's root, so tracking both `$SPX` and `SPY` (or `$RUT`+`IWM`) updates both rows from the same proxy ticks. Green > 0, red < 0, orange otherwise. Institutional trades (single prints with premium ≥ $100k) are marked with an asterisk (*). See **Net Flow & Flow Ratio math (rolling 60 s)** and **Order absorption (grid)**. |
| **Flow Ratio** | **Level 1** (ATM option trades, delta-weighted by each trade's own contract delta) | Rolling 60 s **bullish share of delta exposure**: `flow_ratio = bull_Δ / (bull_Δ + bear_Δ)` where `bull_Δ` / `bear_Δ` are the trailing-60 s changes in the cumulative `delta_buy` / `delta_sell` counters from `get_ticker_flow_metrics_60s` (each print weighted by its own contract's live streamed `DELTA`; REST chain ATM delta of the trade's expiration and static ±0.5 as fallbacks). A proportion in **[0, 1]** — never negative (1.0 = all bullish flow, 0.5 = balanced, 0.0 = all bearish); net flow > 0 ↔ ratio > 0.5. `None` when the window has no flow (< 2 samples / zero volume), displayed as 0.00. Grid coloring: green background > 0.8, red background < 0.2. See **Net Flow & Flow Ratio math (rolling 60 s)**. |
| **OI + Vol Support** | REST option chain (full recompute, ~300 s) | Highest-scoring **PUT-side** strike below spot (OTM, within 20 strikes of ATM) under the weighted composite `Score(K) = ΣOI_put(K) × 0.30 + ΣVol_put(K) × 0.70`, where ΣOI / ΣVol per strike are summed across the **nearest 4 active expirations** (the same aggregation the GEX columns use). Computed by `compute_analytics` (`oi_vol_support`), cached per ticker in `_ticker_analytics_cache`. |
| **OI + Vol Resistance** | REST option chain (full recompute, ~300 s) | Same composite score on the **CALL-side** strikes above spot: `Score(K) = ΣOI_call(K) × 0.30 + ΣVol_call(K) × 0.70`; the highest-scoring strike is displayed (`oi_vol_resistance`). |
| **Upside Probability** | **Kronos Forecast** (historical candles + AI model, 5-minute intervals) | Confidence that price in 30 minutes will be higher than the last known spot price, calculated via Monte Carlo sampling. Method: Generate 5 independent sample paths, compare each price point across all paths to the historical close, count upward movements, divide by total samples. Result = percentage of sample points exceeding historical price. Displays as percentage (0–100%) with green (bullish) if >50%, red (bearish) if <50%. Updates automatically every 5 minutes during market hours, manual refresh anytime. |
| **Volatility Amplification** | **Kronos Forecast** (historical candles + AI model, 5-minute intervals) | Probability that predicted volatility will exceed recent historical volatility (last 2 hours), derived from Monte Carlo variance analysis. Method: Calculate forecast volatility (std of mean forecast prices × sqrt(252)), calculate historical volatility (mean std of returns across all paths × sqrt(252)), compute ratio = forecast_vol / historical_vol. If ratio > 1: amplification = 1.0 - ratio (clamped to [0,1]), else amplification = 1.0. Displays as percentage (0–100%) with green for higher predicted volatility, red for lower. Updates automatically every 5 minutes during market hours, manual refresh anytime. |

Note: the streaming service still computes **trend** (L2 book-imbalance cascade),
**book pressure**, **absorption** and **liquidity flow** internals, but they are
*not rendered as grid columns* anymore — the deep-dive sections below remain
valid as documentation of those service internals.

Refresh cadence: the grid is wrapped in `@st.fragment(run_every=2)` (the
module-level `_flow_grid` in `app.py`), so it updates every 2 seconds. The
parent `render_tabs_frag` runs every 10 s and renders the legend / CSS
once per outer tick via `flow.render_flow_legend_and_style()` so the
static HTML is not re-injected on every 2-second data tick (avoids DOM
flicker). `_flow_grid` is defined at module scope (not nested inside
`render_flow_frag`) so Streamlit does not destroy and recreate it every
10 s.

### Market status indicator
