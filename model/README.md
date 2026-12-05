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
├── prediction.py          # runnable single-series example
├── prediction_batch.py    # runnable batch example
├── kronos_model/          # model weights + config.json (~391 MB)
├── kronos_tokenizer/      # tokenizer weights + config.json (~16 MB)
└── model/                 # stray duplicate copy of the two weight dirs (unused)
```

- The app loads the **top-level** `model/kronos_model` and
  `model/kronos_tokenizer`.
- The nested `model/model/` folder is an unused duplicate and can be deleted.
- `prediction.py` / `prediction_batch.py` execute at import time — run them, do
  not import them.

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
| `generate_forecast` | `generate_forecast(historical_df, pred_len=6, lookback=240, sample_count=5, temperature=1.0, top_p=0.9, verbose=False)` → `(mean_df, confidence)`; draws independent Kronos samples |
| `get_forecast_summary` | `get_forecast_summary(forecast_list, historical_df=None, sample_count=None)` → dict with `change_pct`, `confidence`, `last_price`, `first_price`, `sample_count` |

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

lookback, pred_len = 240, 6
x_df = df[["open", "high", "low", "close", "volume"]].iloc[-lookback:]
x_ts = df["datetime"].iloc[-lookback:]
y_ts = pd.date_range(
    start=df["datetime"].iloc[-1] + pd.Timedelta(minutes=5),
    periods=pred_len, freq="5min", tz="US/Eastern",
)

pred_df = predictor.predict(
    df=x_df, x_timestamp=x_ts, y_timestamp=y_ts,
    pred_len=pred_len, T=1.0, top_p=0.9, sample_count=5,
)
```

### Batch

```python
pred_list = predictor.predict_batch(
    df_list=[df1, df2, df3],
    x_timestamp_list=[x1, x2, x3],
    y_timestamp_list=[y1, y2, y3],
    pred_len=6, T=1.0, top_p=0.9, sample_count=5,
    verbose=False,
)
```

### App-style Kronos forecast

```python
mean_df, confidence = predictor.generate_forecast(
    historical_df, pred_len=6, lookback=240,
    sample_count=5, temperature=1.0, top_p=0.9,
)
summary = predictor.get_forecast_summary(mean_df, historical_df, 5)
# summary["change_pct"], summary["confidence"], ...
```

`generate_forecast` draws `sample_count` **independent Kronos samples** (each a
`predict(..., sample_count=1)` call), averages them bar-by-bar into a mean
`DataFrame`, returns `(mean_df, confidence)`, and caches the raw samples on the
instance. `get_forecast_summary` turns the mean path + historical bars into
`change_pct` (forecast close vs. the last historical close) and `confidence`.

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
| `kronos_enabled` | `True` | Master switch (sidebar checkbox) |
| `kronos_params` | `{pred_len: 6, sample_count: 5, temperature: 1.0, top_p: 0.9}` | Sampling config |
| `kronos_forecaster` | built on first use | Shared `KronosPredictor` |
| `kronos_forecasts_cache` | `{}` | `ticker → {"forecast_df", "forecast_summary"}` |
| `_kronos_update_ts` | `0.0` | Last update epoch seconds (throttle) |

### Update flow

1. One `KronosPredictor` is created and stored in `kronos_forecaster` (device
   via `_kronos_device()`).
2. `_update_kronos_forecast()` reads `candles/{TICKER}_5m.parquet` (fallback
   `_1m`, `_1d`), requires **≥ 400 rows**, and uses the last **240** bars.
3. It calls `generate_forecast(...)` + `get_forecast_summary(...)` and caches
   `{"forecast_df", "forecast_summary"}` per ticker.
4. Auto-refreshes every 5 minutes (`_KRONOS_UPDATE_INTERVAL = 300`) during
   market hours; the **🔄 Refresh Kronos Forecast** button forces an update.
5. UI: sidebar **Kronos Forecast** toggle (`scripts/app_views.py`); the
   forecast overlay on the candlestick chart (`scripts/app_candlesticks.py`).

`forecast_summary` provides `change_pct` (used for logging) and `confidence`.

---

## 8. Data requirements

- File: `candles/{TICKER}_5m.parquet` (preferred), falling back to `_1m` then
  `_1d` in the same directory.
- Columns: `datetime`, `open`, `high`, `low`, `close`, `volume`.
- Minimum **400 rows**; the app slices the last 240 bars as context.
- `datetime` is stored as integer epoch **milliseconds** (as written by
  `scripts/client.py`); the predictor converts it to timezone-aware
  `US/Eastern`. Plain datetime-like columns also work.
- `pred_len` defaults to `6` via `kronos_params`; the code fallback is `120`.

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
| Stale forecasts | Wait for the 5-min refresh or click **🔄 Refresh Kronos Forecast**. |

---

## 10. Best practices

1. Create **one** `KronosPredictor` and keep it in session state; never reload
   per Streamlit rerun.
2. Feed raw OHLCV — normalization is handled internally.
3. Use 5-minute bars with ≥ 400 rows for stable forecasts.
4. Prefer GPU when available; CPU works for portability.
5. Treat forecasts as samples from Kronos: average `sample_count` samples and
   report a confidence range, not a single-path price.

---

## 11. Related files

- `model/kronos.py` — model, tokenizer, predictor (source of truth)
- `model/module.py` — quantizer + transformer building blocks
- `model/__init__.py` — exports and `model_dict`
- `model/prediction.py`, `model/prediction_batch.py` — runnable examples
- `scripts/flow.py` — forecast update, session state, caches, display
- `scripts/app_views.py` — sidebar Kronos toggle
- `scripts/app_candlesticks.py` — candlestick chart + forecast overlay

---

## Revision history

- **2026-12-04** — Replaced "Monte-Carlo" wording with Kronos sampling
  terminology to match what the model actually does.
- **2026-12-03** — Rewrote this README to match the current code: accurate
  `predict` / `predict_batch` / `generate_forecast` / `get_forecast_summary`
  API, real candle path (`candles/`), epoch-ms timestamps, device fallback,
  and the 5-minute auto-refresh. Removed obsolete references to deleted files,
  classes, and non-existent tests.
