# Telegram Alerts — GammaEx

The app pushes push-notification-style alerts to a Telegram chat for:

1. Two strictly-defined **GEX Wall BUY** conditions (CALL / PUT), evaluated only after the GEX-zone trigger has refreshed a ticker's Kronos forecast.
2. A **multi-timeframe 15m / 1h / 4h BUY/SELL signal** evaluated for every ticker in `ticker_list`.

Configuration, generation, and sending are handled by `scripts/telegram_alerts.py`; the send hook fires from the Order Flow fragment.

> Nothing is sent unless `[telegram]` is configured. Without it the feature is silently disabled — no errors, no logs.

---

## Setup

### 1. Create a bot and get the chat ID

- **Bot token**: message [@BotFather](https://t.me/BotsFather) on Telegram → `/newbot` → Choose a username (must end in `bot`) → copy the token (format `123456789:ABC-...`).
- **Chat ID**: send any message to the bot (or add it to a group and post once), then read the ID:

  ```
  curl "https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates"
  ```

  and read `"chat":{"id": ...}` from the JSON. A group ID looks like `-100xxxxxxxxxx`.

- **Groups**: the bot must be a member of the target group. Privacy mode does not block the bot's own `sendMessage` calls, only reading others' messages, but the bot still needs to be added.

### 2. Configure

Add to `.streamlit/config.toml`:

```toml
# Telegram alerts for GEX Wall-based BUY signals.
# Set bot_token and chat_id to enable.
# See https://core.telegram.org/bots for how to create a bot and get your token.
[telegram]
bot_token = "123456:ABC-YOUR-TOKEN"
chat_id   = "-1001234567890"
```

Environment overrides (take precedence over config.toml, useful for service deployments):

| Variable | Purpose |
|---|---|
| `GEX_TELEGRAM_BOT_TOKEN` | Bot token override |
| `GEX_TELEGRAM_CHAT_ID` | Chat ID override |

Both values are loaded in `scripts/config.py` into `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.

### 3. Restart

Restart the Streamlit app — config is read once at import time.

### 4. Verify

Send a test alert:

```
.venv/bin/python -c "
from scripts import telegram_alerts
print(telegram_alerts.send_telegram_alerts(['TEST | pipeline check']))
"
```

`True` means the Telegram API accepted the message (HTTP 200) — check the chat. `False` with `Telegram not configured` in the log means the config isn't loading; `Failed to send` means a network or API problem (e.g. wrong token, bot not in the chat).

---

## Alert conditions

Only two BUY signals are alerted. `generate_telegram_alerts(tickers)` evaluates them **only for the tickers whose Kronos forecast was just refreshed by the GEX-zone trigger** — i.e. spot is inside a stable Put-Wall or Call-Wall zone. There is no separate all-ticker alert scan.

### BUY CALL

All of the following must be true:

```
Spot_Price < Put_Wall + (Strike_Spacing / 4)
NET_GEX > 0
```

Spot is below the upper edge of the **Put Wall** support zone and net Gamma Exposure is positive (demand-side bullish). Requires the Put Wall to be **STABLE**.

### BUY PUT

All of the following must be true:

```
Spot_Price > Call_Wall - (Strike_Spacing / 4)
NET_GEX < 0
```

Spot is above the lower edge of the **Call Wall** resistance zone and net Gamma Exposure is negative (demand-side bearish). Requires the Call Wall to be **STABLE**.

### Stability gate

A wall counts as STABLE only after surviving `_WALL_STABLE_REFRESHES = 2` consecutive unchanged refreshes, checked via `_wall_is_stable()` against the `_wall_stability` session-state tracker (same threshold as the UI). Unstable walls never alert, even if the price condition is met.

### Deduplication

- One alert per ticker + signal type while the condition remains **active** — tracked in `_alert_state` session state (`{symbol: {"call": last_ts, "put": last_ts}}`).
- Leaving the wall zone clears both timestamps (`clear_alert_timestamps()`), so a later re-entry re-alerts even though the alert scan only runs on Kronos refreshes.
- At most **5 alerts** per refresh cycle.

### Never sent (GEX-wall alerts)

- SELL, HOLD, WAIT, neutral, or speculative signals
- Alerts for unstable walls or incomplete data (missing spot/walls/snapshot)
- Any commentary — if no signal qualifies, nothing is output

---

## Multi-timeframe signal alerts

Every **5 minutes** during regular market hours, `maybe_send_mtf_alerts()` scans
each ticker in `ticker_list` (falling back to the `ticker_list.json` file) on a
worker thread. It evaluates this rule set, implemented by
`gold_trading_signal()` in `scripts/telegram_alerts.py`:

```python
# 1. Higher timeframe trend (4h)
bullish_trend = df_4h["close"].iloc[-1] > df_4h["ema_200"].iloc[-1]
bearish_trend = df_4h["close"].iloc[-1] < df_4h["ema_200"].iloc[-1]

# 2. Momentum confirmation (15m)
bullish_momentum = df_15m["adx"].iloc[-1] > 20 and df_15m["rsi"].iloc[-1] > 55
bearish_momentum = df_15m["adx"].iloc[-1] > 20 and df_15m["rsi"].iloc[-1] < 45

# 3. Breakout detection (prior 20 bars of the 15m series)
breakout_high = df_15m["close"].iloc[-1] > df_15m["high"].shift(1).rolling(20).max().iloc[-1]
breakout_low  = df_15m["close"].iloc[-1] < df_15m["low"].shift(1).rolling(20).min().iloc[-1]

# 4. Signal
if bullish_trend and bullish_momentum and breakout_high: -> "BUY"
if bearish_trend and bearish_momentum and breakout_low:   -> "SELL"
```

Indicator columns are computed with `pandas_ta_classic` exactly like the
Candlesticks tab: `adx` (`ta.adx(high, low, close, length=14)`), `rsi`
(`ta.rsi(close, length=14)`) and `ema_200` (`ta.ema(close, length=200)`).
`df_1h` is accepted by the signature but the current rule set does not use it,
so the scanner only loads the 15m and 4h frames.

Candle data comes from the shared `candles/*.parquet` cache. A stale/empty
timeframe is refreshed with `fetch_candles_smart()` through the same path the
Candlesticks tab uses. The `15m` / `1h` / `4h` frames follow the app's shared
`TIMEFRAMES` schema, so the alert lines up with what the Candlesticks tab
shows. If the 4h cache has fewer than ~200 bars, the daily EMA 200 is used as
the higher-timeframe trend filter instead.

Deduplication mirrors the GEX alerts: one alert per ticker while the same
signal stays active. A flat signal (`None`) clears the state, so a later
re-trigger alerts again. Signals are never combined with GEX-wall alerts —
they are sent under a separate **MTF Signal Alerts** Telegram header.

Example:

```
🟢 AAPL | MTF BUY | 250.25 | ADX 32.1 | RSI 61.2 | 4H above EMA200
🔴 TSLA | MTF SELL | 345.50 | ADX 28.7 | RSI 38.4 | 4H below EMA200
```

---

## VWAP computation

The VWAP used in the alert gates is a session-anchored 1-minute VWAP computed from the Parquet candle cache, with automatic fallback for index tickers:

| Ticker | Volume | VWAP source |
|---|---|---|
| **SPY, IWM, QQQ, AAPL, …** (equities) | Real volume in parquet | Own volume-weighted VWAP (`Σ typical_price × volume / Σ volume`) |
| **$SPX, SPX** | Zero (index) | **SPY** VWAP (volume-weighted) |
| **$RUT, RUT** | Zero (index) | **IWM** VWAP (volume-weighted) |
| **$NDX, NDX** | Zero (index) | **QQQ** VWAP (volume-weighted) |

- VWAP is session-anchored: resets at the first bar at/after 9:30 ET of a new ET date (same RTH logic as the charts).
- Index tickers without parquet data or with all-zero volume transparently delegate to their proxy ETF and cache the result.
- Results are memoized per ticker for **60 seconds** to avoid redundant disk reads.
- If the cache is older than 5 minutes, a fresh fetch from the Schwab API is attempted (when a live client is available).

---

## Message format

```
<emoji> GEX: +123,456,789 | SYMBOL | 250.25 | BUY CALL 250.00 @ 45.25 | Kronos: $251.10 | Exp: 2024-12-20
```

- One line per alert, joined with `\n`, maximum 5 lines.
- The optional `| Kronos: $X.XX` field is the ticker's last cached predicted close
  (`kronos_forecasts_cache`). It comes from the Order Flow **🔄 All Kronos
  Forecasts** refresh or the GEX-zone auto-refresh, and is omitted until a
  forecast exists.
- Sent as HTML (`parse_mode: HTML`) so the header renders bold.
- The GEX field leads the line with a direction emoji:
  - 🟢 — positive net GEX (BUY CALL condition)
  - 🔴 — negative net GEX (BUY PUT condition)
  - ⚪ — zero net GEX (edge case, neutral)
  - N/A — missing data
- The option price (`@ ...`) comes from the wall snapshot prices, falling back to the snapshot's ATM option price, then `N/A`.

---

## Runtime integration

`render_flow_frag()` (`scripts/flow.py`, runs every 2 s while the Order Flow tab is open) refreshes Kronos forecasts for tickers in a stable wall zone, then alerts only for the tickers that were actually refreshed:

1. `_maybe_update_kronos_on_zone()` returns the display symbols whose forecast it updated (zone entry, or the 60 s in-zone refresh — `kronos_enabled` must be on).
2. `_maybe_send_telegram_alerts(tickers)` skips silently if that list is empty or `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` is empty.
3. Call `generate_telegram_alerts(tickers)` → list of alert strings for just those tickers.
4. If non-empty, `send_telegram_alerts()` POSTs to `https://api.telegram.org/bot<token>/sendMessage` (10 s timeout, `urllib`, no external dependency).

Because GEX-wall alerts are tied to the Kronos refresh, disabling `kronos_enabled` also disables that alert path. Alerts only generate while the app is running with a logged-in client and the Order Flow fragment is refreshing.

The multi-timeframe scan is independent of Kronos. `render_flow_frag()` also calls `maybe_send_mtf_alerts()`, which:

1. Returns immediately outside 09:30–16:00 ET (or when Telegram is unconfigured).
2. Throttles to one scan every `MTF_SCAN_INTERVAL_SECS` (300 s).
3. Spawns a daemon `mtf-signal-scan` worker and returns, so candle refresh I/O never blocks the 2 s fragment.
4. Evaluates `gold_trading_signal()` for every tracked ticker and sends any changed BUY/SELL signals.

---

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| No alerts, no log output | Telegram not configured (missing/empty `[telegram]` values) — the pre-send check returns silently. Verify with the config-load check below. |
| Test send returns `False` | Token wrong (Telegram returns 401) or bot not in the target chat (403). Read the app log for `Failed to send Telegram alert: ...`. |
| Config edits have no effect | App not restarted — `config.py` reads the TOML once at import. |
| Configured but never alerts live | Normal if no qualifying setup: price must be inside a *stable* wall zone, spot must be on the correct side of VWAP, GEX must match direction, and the signal must be *fresh* (not active-when-last-alerted). Silence ≠ broken. |
| Duplicate-looking alerts | A condition that deactivates and re-triggers intentionally re-alerts; dedup is per condition, not per day. |

Config-load check (prints booleans, not the secret values):

```
.venv/bin/python -c "
from scripts import config
print(bool(config.TELEGRAM_BOT_TOKEN), bool(config.TELEGRAM_CHAT_ID))
"
```

---

## Files

| File | Role |
|---|---|
| `scripts/telegram_alerts.py` | GEX condition evaluation, multi-timeframe `gold_trading_signal()`, dedup state, Telegram send |
| `scripts/flow.py` | `_maybe_update_kronos_on_zone()` → `_maybe_send_telegram_alerts(tickers)` and `_maybe_send_mtf_telegram_alerts()` hooks in `render_flow_frag()` |
| `scripts/config.py` | Loads `[telegram]` bot_token/chat_id + env overrides |
| `.streamlit/config.toml` | User configuration (`[telegram]` section) |
| `.streamlit/config.toml.example` | Documented template for the section |
