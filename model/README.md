# Kronos Model (`model/`)

Kronos is a decoder-only transformer for financial **OHLCV** time series,
vendored from `NeoQuasar/Kronos-base`. It has two pieces — a tokenizer and an
autoregressive model — wrapped by `KronosPredictor`, which handles
normalization, Kronos sampling, and forecasting.

---

## 1. Quick facts

| Item | Value |
|------|-------|
| Base model | `NeoQuasar/Kronos-base` |
| Parameters | ~102M (`d_model=832`, `n_layers=12`, `n_heads=16`, `ff_dim=2048`) |
| Tokenizer | `NeoQuasar/Kronos-Tokenizer-base` (`d_model=256`, 4 enc / 4 dec layers) |
| Quantization | `BSQuantizer` (10 + 10 bits) |
| Model weights | `model/kronos_model/model.safetensors` (~391 MB) |
| Tokenizer weights | `model/kronos_tokenizer/model.safetensors` (~16 MB) |
| App device / context | `cuda:0` when available else `cpu`; `max_context=512` |

---

## 2. Layout

```
model/
├── README.md              # this file
├── __init__.py            # exports + model_dict / get_model_class
├── kronos.py              # KronosTokenizer, Kronos, KronosPredictor
├── module.py              # BSQuantizer, RoPE attention, transformer blocks
├── prediction.py          # runnable single-series example (refreshes the parquet first)
├── prediction_batch.py    # runnable batch example (ticker_list.json, 5m, refreshes parquets first)
├── kronos_model/          # model weights + config.json (~391 MB)
├── kronos_tokenizer/      # tokenizer weights + config.json (~16 MB)
└── model/                 # stray duplicate copy of the two weight dirs (unused)
```

- The app loads the **top-level** `model/kronos_model` and
  `model/kronos_tokenizer`.
- The nested `model/model/` folder is an unused duplicate and can be deleted.
- `prediction.py` / `prediction_batch.py` guard execution with
  `if __name__ == "__main__"` and can be run or imported safely.

---

## 3. Requirements

- `torch >= 2.0`, `pandas`, `numpy`, `tqdm`, `huggingface_hub`, `safetensors`
- Python 3.12 (the app's `.venv`)
- GPU optional (CPU works)

---

## 4. Public API

Exported from `model/__init__.py`:

```python
from model import KronosTokenizer, Kronos, KronosPredictor

model_dict = {
    "kronos_tokenizer": KronosTokenizer,
    "kronos": Kronos,
    "kronos_predictor": KronosPredictor,
}
get_model_class("kronos")   # -> Kronos
```

### `KronosTokenizer`

`torch.nn.Module` + `PyTorchModelHubMixin`.

| Method | Purpose |
|--------|---------|
| `KronosTokenizer.from_pretrained(path)` | Load tokenizer from a local directory |
| `tokenizer.encode(x, half=False)` | Bars → `(s1_ids, s2_ids)` tokens |
| `tokenizer.decode(x, half=False)` | Tokens → reconstructed bars |
| `tokenizer.indices_to_bits(x, half=False)` | Indexes → bit codes |

### `Kronos`

`torch.nn.Module` + `PyTorchModelHubMixin`.

| Method | Purpose |
|--------|---------|
| `Kronos.from_pretrained(path)` | Load model from a local directory |
| `model.forward(s1_ids, s2_ids, stamp=None, padding_mask=None, use_teacher_forcing=False, s1_targets=None)` | Full forward pass |
| `model.decode_s1(...)` / `model.decode_s2(...)` | Decode the two token streams |

### `KronosPredictor`

```python
KronosPredictor(model, tokenizer, device=None, max_context=512, clip=5)
```

- `device=None` auto-selects `cuda:0` → `mps` → `cpu`.
- `max_context=512` is the maximum history length in bars.
- `clip=5` bounds normalized inputs to `±clip`.

| Method | Signature / returns |
|--------|---------------------|
| `predict` | `predict(df, x_timestamp, y_timestamp, pred_len, T=1.0, top_k=0, top_p=0.9, sample_count=1, verbose=True)` → `DataFrame` indexed by `y_timestamp` with `open, high, low, close, volume, amount` |
| `predict_batch` | `predict_batch(df_list, x_timestamp_list, y_timestamp_list, pred_len, ...)` → `list[DataFrame]` in input order |
| `generate` | `generate(x, x_stamp, y_stamp, pred_len, T, top_k, top_p, sample_count, verbose)` — low-level tensor path |

**Input contract:** `open/high/low/close` required; `volume` optional (zeros
if missing); `amount` derived from `volume × mean(price)` if absent.
Normalization is internal — pass raw prices. NaN prices raise `ValueError`.
`len(y_timestamp) == pred_len`; in `predict_batch`, all series share history
length and `pred_len`.

**Timestamps:** numeric `datetime` is treated as epoch **milliseconds** and
converted to `US/Eastern`; the prediction frequency is inferred from the bar
spacing (5m/1m/1d all work). `x_timestamp` / `y_timestamp` must be a
`pandas.Series` or `DatetimeIndex` (only `minute, hour, weekday, day, month`
are used).

Sampling is controlled by `T` (temperature), `top_k`, `top_p`, and
`sample_count`.

---

## 5. Usage

### Single series

```python
import pandas as pd
from model import Kronos, KronosTokenizer, KronosPredictor

tokenizer = KronosTokenizer.from_pretrained("model/kronos_tokenizer")
model = Kronos.from_pretrained("model/kronos_model")
predictor = KronosPredictor(model, tokenizer, device="cuda:0", max_context=512)

lookback, pred_len = 256, 4
x_df = df[["open", "high", "low", "close", "volume"]].iloc[-lookback:]
x_ts = df["datetime"].iloc[-lookback:]
y_ts = pd.date_range(
    start=df["datetime"].iloc[-1] + pd.Timedelta(minutes=5),
    periods=pred_len, freq="5min", tz="US/Eastern",
)

pred_df = predictor.predict(
    df=x_df, x_timestamp=x_ts, y_timestamp=y_ts,
    pred_len=pred_len, T=1.0, top_p=0.9, sample_count=1,
)
```

### Batch

```python
pred_list = predictor.predict_batch(
    df_list=[df1, df2, df3],
    x_timestamp_list=[x1, x2, x3],
    y_timestamp_list=[y1, y2, y3],
    pred_len=4, T=1.0, top_p=0.9, sample_count=1,
    verbose=False,
)
```

### App-style Kronos forecast

`model/prediction.py` wraps the predictor and refreshes the parquet first:

```python
from model.prediction import generate_prediction, initialize_models

predictor = initialize_models()          # or reuse the session predictor
pred_df, formatted, expected_return, max_drawdown, volatility = generate_prediction(
    "SPY", "5m", 256, 4,
    temperature=1.0, top_p=0.9, sample_count=1,
    predictor=predictor,
)
```

`model/prediction_batch.py` does the same for every ticker in
`ticker_list.json` and returns dashboard cache entries:

```python
from model.prediction_batch import run_batch

entries = run_batch(predictor=predictor)   # {ticker: {"forecast_df", "forecast_summary"}}
```

`run_batch` refreshes each parquet, calls `predict_batch` once, and anchors
every series to the newest last bar so all tickers predict the same future
timestamps.

---

## 6. Model loading & offline use

```python
# Weights are already present; this loads from the local directories.
tokenizer = KronosTokenizer.from_pretrained("model/kronos_tokenizer")
model = Kronos.from_pretrained("model/kronos_model")
```

- No network access is needed at runtime. Set `HF_HUB_OFFLINE=1` to guarantee
  it.
- To (re)download, use
  `huggingface_hub.snapshot_download(repo_id=..., local_dir=...)` with
  `NeoQuasar/Kronos-Tokenizer-base` and `NeoQuasar/Kronos-base`.
- `from_pretrained` is called with a directory, not `local_files_only=True`.

---

## 7. App integration (`scripts/flow.py`)

### Session state

| Key | Default | Meaning |
|-----|---------|---------|
| `kronos_enabled` | `True` | Master switch for the Order Flow refresh button and GEX-zone trigger |
| `kronos_forecaster` | built on first use | Shared `KronosPredictor` |
| `kronos_forecasts_cache` | `{}` | `ticker → {"forecast_df", "forecast_summary"}` |
| `kronos_result_{symbol}` | — | Latest Kronos-tab result (selected ticker) |
| `_kronos_zone_state` / `_kronos_zone_last_update` | `{}` | Per-ticker zone entry state and throttle timestamps |

### Update flow

1. One `KronosPredictor` is created and stored in `kronos_forecaster` (device
   via `_kronos_device()`).
2. `_update_kronos_forecast()` delegates to
   `model.prediction_batch.run_batch()`, the same path the
   **🔄 All Kronos Forecasts** button uses. It refreshes each
   ticker's `candles/{TICKER}_5m.parquet` from Schwab, requires
   **≥ 256 rows**, and feeds the last **256** bars as one batch.
3. `run_batch()` returns `{"forecast_df", "forecast_summary"}` per ticker,
   which `_update_kronos_forecast()` stores in `kronos_forecasts_cache`.
4. The **🔄 All Kronos Forecasts** button re-runs the batch; there is
   no separate timer. When spot enters a stable call/put wall range, the
   affected ticker is refreshed through `generate_prediction()` with
   `5m`, `lookback=256`, `pred_len=4`, `sample_count=1`, `T=1.0`,
   `top_p=0.9` (see `_maybe_update_kronos_on_zone()` in `scripts/flow.py`).
5. UI: the **Kronos** tab (`scripts/app_kronos.py`) renders the per-ticker
   sliders and forecast table; the Order Flow tab's **Kronos Forecast** column
   reads `kronos_forecasts_cache`.

`forecast_summary` carries `change_pct`, `current_close`, `predicted_close`,
`timeframe`, `lookback`, `pred_len`, `sample_count`, `temperature`, `top_p`.

---

## 8. Data requirements

- File: `candles/{TICKER}_5m.parquet` (refreshed from Schwab right before it
  is read); the single-ticker Kronos tab uses the selected timeframe.
- Columns: `datetime`, `open`, `high`, `low`, `close`, `volume`.
- The batch requires **≥ 256 rows** and slices the last 256 bars as context;
  the single-ticker tab defaults to a 400-bar lookback (clamped to the data).
- `datetime` is stored as integer epoch **milliseconds** (as written by
  `scripts/client.py`); the predictor converts it to timezone-aware
  `US/Eastern`. Plain datetime-like columns also work.
- Batch `pred_len` is hard-coded to `4` (`model/prediction_batch.py`); the
  single-ticker tab defaults to `120`.

---

## 9. Troubleshooting

| Symptom | Fix |
|---------|-----|
| CUDA error | Device is auto-selected (`cuda:0` → `cpu`); force CPU via `_kronos_device()` if needed. |
| `ValueError: Input DataFrame contains NaN` | Clean price/volume NaNs before predicting. |
| `y_timestamp length … should equal pred_len` | Ensure `len(y_timestamp) == pred_len`. |
| Batch length error | All `df_list` histories and `pred_len` must match. |
| Out of memory | Reduce `max_context`, `sample_count`, or `pred_len`. |
| Slow first call | First load reads ~391 MB of weights; reuse the cached predictor. |
| Stale forecasts | Click **🔄 All Kronos Forecasts** (Order Flow) or **🔄 Kronos Forecast** (Kronos tab); every forecast path refreshes the parquet from Schwab first. |

---

## 10. Best practices

1. Create **one** `KronosPredictor` and keep it in session state; never reload
   per Streamlit rerun.
2. Feed raw OHLCV — normalization is handled internally.
3. Use 5-minute bars: the batch/zone path requires ≥ 256 rows (256-bar
   context); the Kronos tab defaults to a 400-bar lookback.
4. Prefer GPU when available; CPU works for portability.
5. Treat forecasts as samples from Kronos: raise `sample_count` to average
   several paths and report their dispersion, not a single-path price.

**Optimal sampling parameters vary by market regime:**
- **Trending Markets:** Use lower temperature (T=0.7) and higher sample_count (5) to reduce noise
- **Ranging Markets:** Increase T to 1.2 to capture false breakout scenarios
- **High Volatility:** Reduce top_p to 0.8 for more conservative predictions

---

## 11. Related files

- `model/kronos.py` — model, tokenizer, predictor (source of truth)
- `model/module.py` — quantizer + transformer building blocks
- `model/__init__.py` — exports and `model_dict`
- `model/prediction.py`, `model/prediction_batch.py` — runnable examples
- `scripts/flow.py` — forecast cache, Order Flow column, GEX-zone trigger
- `scripts/app_kronos.py` — Kronos tab controls and forecast table
- `scripts/client.py` — candle cache read/write + `fetch_candles_smart`

---

## Revision history

- **2026-12-09** — Documented the refresh-before-read parquet path, the
  `sample_count` parameter, `prediction_batch.run_batch()`, and the per-ticker
  GEX-zone refresh. Removed the deleted `generate_forecast` /
  `get_forecast_summary` API and the stale 5-minute auto-refresh references.
- **2026-12-04** — Replaced "Monte-Carlo" wording with Kronos sampling
  terminology to match what the model actually does.
- **2026-12-03** — Rewrote this README to match the current code: accurate
  `predict` / `predict_batch` / `generate_forecast` / `get_forecast_summary`
  API, real candle path (`candles/`), epoch-ms timestamps, device fallback,
  and the 5-minute auto-refresh. Removed obsolete references to deleted files,
  classes, and non-existent tests.
