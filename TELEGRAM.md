# Telegram Alerts — GammaEx

The app pushes push-notification-style alerts to a Telegram chat for two
independent rule sets evaluated for every ticker in `ticker_list`:

- **GEX wall-zone alerts** — spot sitting within `spacing / 4` of a Put or
  Call wall, gated by 1m RSI (`< 30` for BUY CALL, `> 70` for BUY PUT).
- **Multi-timeframe BUY/SELL signals** — 15m momentum and the 4h trend (the
  1h argument is accepted but unused).

Configuration, generation, and sending are handled by
`scripts/telegram_alerts.py`; the send hook fires from the Walls
fragment.

> Nothing is sent unless `[telegram]` is configured. Without it the feature is silently disabled — no errors, no logs.

---

## Setup

### 1. Create a bot and get the chat ID

- **Bot token**: message [@BotFather](https://t.me/BotFather) on Telegram → `/newbot` → Choose a username (must end in `bot`) → copy the token (format `123456789:ABC-...`).
- **Chat ID**: send any message to the bot (or add it to a group and post once), then read the ID:

  ```
  curl "https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates"
  ```

  and read `"chat":{"id": ...}` from the JSON. A group ID looks like `-100xxxxxxxxxx`.

- **Groups**: the bot must be a member of the target group. Privacy mode does not block the bot's own `sendMessage` calls, only reading others' messages, but the bot still needs to be added.

### 2. Configure

Add to `.streamlit/config.toml`:

```toml
# Telegram alerts for MTF BUY/SELL signals.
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
print(telegram_alerts.send_mtf_alerts(['TEST | pipeline check']))
"
```

`True` means the Telegram API accepted the message (HTTP 200) — check the chat. `False` with `Telegram not configured` in the log means the config isn't loading; `Failed to send` means a network or API problem (e.g. wrong token, bot not in the chat).

---

## Multi-timeframe signal alerts (15m / 4h)

Every **5 minutes** during regular market hours, `maybe_send_mtf_alerts()` scans
each ticker in `ticker_list` (falling back to the `ticker_list.json` file) on a
worker thread. It evaluates this rule set, implemented by
`gold_trading_signal()` in `scripts/walls.py` (shared with the Walls grid's
`gold_trading_signal` column):

```python
def gold_trading_signal(df_15m, df_1h, df_4h):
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
    if bullish_trend and bullish_momentum and breakout_high: return "BUY"
    if bearish_trend and bearish_momentum and breakout_low:  return "SELL"
    return None
```

Indicator columns are computed with `pandas_ta_classic` exactly like the
Candlesticks tab.

Signal constants in `scripts/walls.py`:

* `MTF_ADX_LENGTH = 14`, `MTF_RSI_LENGTH = 14`, `MTF_EMA_LENGTH = 200`
* `MTF_BREAKOUT_BARS = 20`
* ADX threshold > 20, RSI bullish > 55, RSI bearish < 45

Scan cadence in `scripts/telegram_alerts.py`:

* `MTF_SCAN_INTERVAL_SECS = 300` — scan every 5 minutes

`adx` = `ta.adx(high, low, close, length=MTF_ADX_LENGTH)`, `rsi` = `ta.rsi(close, length=MTF_RSI_LENGTH)` and `ema_200` = `ta.ema(close, length=MTF_EMA_LENGTH)`.

`df_1h` is accepted by the signature but the current rule set does not use it,
so the scanner only loads the 15m and 4h frames.

Candle data comes from the shared `candles/*.parquet` cache. A stale/empty
timeframe is refreshed with `fetch_candles_smart()` through the same path the
Candlesticks tab uses. The `15m` and `4h` frames follow the app's shared
`TIMEFRAMES` schema, so the alert lines up with what the Candlesticks tab
shows (`1h` is not loaded because the MTF rule set does not use it; the
wall-zone rules load `1m` with RSI only). If the 4h
cache has fewer than ~200 bars, the daily EMA 200 is used as the
higher-timeframe trend filter instead.

Deduplication keeps one alert per ticker while the same signal stays active.
A flat signal (`None`) clears the state, so a later re-trigger alerts again.
Alerts are sent under the **MTF Signal Alerts** Telegram header.

For MTF BUY signals the Call one strike above ATM is appended as `BUY CALL {strike} @ {call_price}` with `strike = atm_strike + strike_spacing`; for MTF SELL signals the Put one strike below ATM is appended as `BUY PUT {strike} @ {put_price}` with `strike = atm_strike - strike_spacing`. The ATM strike is calculated from spot via `calculate_atm_strike` and the spacing via `get_strike_spacing(spot)`. The option price is quoted for that shifted strike (falling back to `N/A` if unavailable).

The shifted contract's mark is fetched via REST using its OCC symbol (including the index-option root for `SPX` / `RUT` / `NDX`); if the quote is unavailable, the price displays as `N/A`.

When available, the GEX walls are also appended as `Support (Put wall): {put_wall} | Resistance (Call wall): {call_wall}`.

The front expiration is appended in `MM-DD` format as `| Exp: MM-DD` (omitted when no expiration is available).

Net GEX is also shown with direction emoji and numeric value: `🟢 GEX: +123,456` for positive net GEX, `🔴 GEX: -78,901` for negative, `⚪ GEX: 0` for zero.

The ATM service snapshot is passed into the MTF scan worker from the Streamlit script thread; `st.session_state` is not accessible on the background worker thread. If the live snapshot has no spot yet, the signal bar's close is used to compute the ATM strike.

MTF alerts are chunked into groups of 20 lines per Telegram message to stay under the API's 4,096-character limit.

Example (`MTF Signal Alerts` header):

```
🟢 AAPL | MTF BUY | 250.25 | ADX 32.1 | RSI 61.2 | 4H above EMA200 | 🟢 GEX: +123,456 | BUY CALL 252.5 @ 1.84 | Support (Put wall): 245 | Resistance (Call wall): 255 | Exp: 12-19
🔴 TSLA | MTF SELL | 345.50 | ADX 28.7 | RSI 38.4 | 4H below EMA200 | 🔴 GEX: -78,901 | BUY PUT 342.5 @ 1.52 | Support (Put wall): 340 | Resistance (Call wall): 350 | Exp: 12-19
```

---

## GEX wall-zone alerts

The same 5-minute scan also checks each ticker's live spot against its GEX
Put Wall (support) and Call Wall (resistance) from the ATM service snapshot.
A wall-zone alert fires when spot is inside `spacing / 4` of a wall on the
correct side **and** the 1m RSI confirms the direction:

| Rule | Zone condition | 1m RSI (`df['rsi'].iloc[-1]`) | Alert | Recommended leg |
|---|---|---|---|---|
| Put-wall support (bullish) | `put_wall < spot < put_wall + spacing/4` | `< 30` | `BUY CALL` | Buy the CALL at the `ATM strike` @ call mark |
| Put-wall break (bearish) | `put_wall > spot > put_wall - spacing/4` | `> 70` | `BUY PUT` | Buy the PUT at the `ATM strike` @ put mark |
| Call-wall rejection (bearish) | `call_wall > spot > call_wall - spacing/4` | `> 70` | `BUY PUT` | Buy the PUT at the `ATM strike` @ put mark |
| Call-wall breakout (bullish) | `call_wall < spot < call_wall + spacing/4` | `< 30` | `BUY CALL` | Buy the CALL at the `ATM strike` @ call mark |

Implementation details (`scripts/telegram_alerts.py`):

* `rsi` is the **1m** frame's RSI (`WALL_ALERT_RSI_TIMEFRAME = "1m"`,
  `pandas_ta_classic.ta.rsi(close, length=14)` via `MTF_FRAME_INDICATORS["1m"]`,
  loaded/refreshed like the other frames).  `RSI < 30` gates BUY CALL and
  `RSI > 70` gates BUY PUT; thresholds are strict.
* Only live spot, the snapshot's `put_wall` / `call_wall`, and the 1m RSI are
  required — no candle-direction check.  Zone boundaries are strict: spot
  exactly at `wall ± spacing/4` does not fire.
* `spacing` is the ticker's chain-derived strike increment
  (`walls.get_strike_increment`, same source as the grid's Spot-cell zone
  coloring), falling back to `get_strike_spacing(spot)` when the chain has not
  been seen yet.
* `ATM strike` is `round(spot / spacing) * spacing`.  Both BUY CALL and
  BUY PUT target that ATM strike (no `± spacing` offset, unlike MTF alerts);
  the leg's price is the REST mark for that strike (`C` for BUY CALL, `P` for
  BUY PUT), falling back to `N/A`.
* `spot` comes from the live ATM snapshot, falling back to the 15m bar's close
  (then the 1m bar's close) when no snapshot spot is available yet.
* Dedup is per ticker + wall-zone signal (`BUY CALL` / `BUY PUT`): an active
  setup alerts once and re-alerts only after it stops matching.  A transient
  data gap (missing spot / wall / 1m RSI) keeps the dedup state so the same
  setup does not re-alert when data returns.
* Alerts are sent under the **GEX Wall Alerts** header, chunked 20 lines per
  message.

Example (`GEX Wall Alerts` header):

```
🟢 AAPL | 250.10 | BUY CALL 250 @ 1.84 | Exp: 12-19 | Support: 250 | Resistance: 255
🔴 TSLA | 345.50 | BUY PUT 345 @ 1.52 | Exp: 12-19 | Support: 340 | Resistance: 346
```

---

## Message format

MTF header: `<b>MTF Signal Alerts</b>`

```
<emoji> SYMBOL | MTF BUY | 250.25 | ADX 32.1 | RSI 61.2 | 4H above EMA200 | 🟢 GEX: +123,456 | BUY CALL 252.5 @ 1.84 | Support (Put wall): 245 | Resistance (Call wall): 255 | Exp: 12-19
```

- Lines are chunked into groups of 20 per Telegram message.
- Expiration is shown as `MM-DD` in `| Exp: MM-DD` and is omitted when unavailable.
- BUY alerts recommend `BUY CALL` at `atm_strike + spacing`; SELL alerts recommend `BUY PUT` at `atm_strike - spacing`. The quoted price is for that shifted strike, falling back to `N/A`.
- GEX and walls are appended when available; the 4H EMA200 trend is always included in the line.
- Sent as HTML (`parse_mode: HTML`) so the message header renders bold.

---

## Runtime integration

`render_flow_frag()` (`scripts/walls.py`, runs every 2 s while the Walls tab is open) calls `_maybe_send_mtf_telegram_alerts()`, which delegates to `telegram_alerts.maybe_send_mtf_alerts(tickers, client, atm_svc)`:

1. Returns immediately outside 09:30–16:00 ET (or when Telegram is unconfigured).
2. Throttles to one scan every `MTF_SCAN_INTERVAL_SECS` (300 s) and skips if a scan thread is already running.
3. Spawns a daemon `mtf-signal-scan` worker and returns, so candle refresh I/O never blocks the 2 s fragment.
4. Evaluates the GEX wall-zone rules and `gold_trading_signal()` for every tracked ticker via `generate_telegram_alerts()`; wall-zone alerts are sent under **GEX Wall Alerts** and changed BUY/SELL MTF signals under **MTF Signal Alerts**.

The scan is independent of Kronos.

---

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| No alerts, no log output | Telegram not configured (missing/empty `[telegram]` values) — the pre-send check returns silently. Verify with the config-load check below. Also check the market-hours gate. |
| Test send returns `False` | Token wrong (Telegram returns 401) or bot not in the target chat (403). Read the app log for `Failed to send Telegram alert: ...`. |
| Config edits have no effect | App not restarted — `config.py` reads the TOML once at import. |
| Configured but never alerts live | Normal if no qualifying setup: the signal must be *fresh* (not active-when-last-alerted) and candle/indicator data must be available. Silence ≠ broken. |
| `@ N/A` on an alert | The REST quote for the shifted strike (MTF or wall-zone target) was unavailable or the target OCC symbol could not be built. |
| Duplicate-looking alerts | A signal that goes flat and re-triggers intentionally re-alerts; dedup is per active signal, not per day. |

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
| `scripts/telegram_alerts.py` | Alert scanning/orchestration (`maybe_send_mtf_alerts`, `generate_telegram_alerts`), wall-zone + MTF rules, per-rule dedup state, shifted-strike pricing, Telegram send |
| `scripts/walls.py` | Shared `gold_trading_signal()` / signal frame loading, `get_strike_increment()`, Walls grid + zone coloring, `_maybe_send_mtf_telegram_alerts()` hook in `render_flow_frag()` |
| `scripts/config.py` | Loads `[telegram]` bot_token/chat_id + env overrides |
| `.streamlit/config.toml` | User configuration (`[telegram]` section) |
| `.streamlit/config.toml.example` | Documented template for the section |
