"""Batch Kronos forecasts: 5m predictions for every tracked ticker.

The single-ticker helpers live in :mod:`model.prediction` (candle loading,
timestamp spacing, output formatting, model loading), so this module only adds
the candle refresh and the batch loop.  Every ticker's parquet is refreshed
from the Schwab API right before it is read, so the batch never forecasts from
a stale cache.

The dashboard's **🔄 All Kronos Forecasts** button calls
:func:`run_batch`, which returns entries ready for
``st.session_state["kronos_forecasts_cache"]``.  From the repo root:

    python model/prediction_batch.py
"""
import json
import sys
from pathlib import Path

import pandas as pd

# Make ``import model...`` work regardless of the current working directory.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from model.prediction import (  # noqa: E402 - repo root must be on sys.path first
    _EASTERN_TZ,
    _candle_cache_path,
    _future_timestamps,
    _read_candles,
    format_prediction_output,
    initialize_models,
    refresh_candles,
)

# Hard-coded sampling / batching settings.
TIMEFRAME = "5m"
LOOKBACK = 256
PRED_LEN = 4
TEMPERATURE = 1.0
TOP_P = 0.9
SAMPLE_COUNT = 1
VERBOSE = True

_TICKER_LIST_FILE = _REPO_ROOT / "ticker_list.json"


def load_tickers() -> list[str]:
    """Read the app's ``ticker_list.json`` from the repo root."""
    with _TICKER_LIST_FILE.open(encoding="utf-8") as fh:
        return [ticker for ticker in json.load(fh) if ticker]


def _candle_path(ticker: str, timeframe: str) -> Path | None:
    """Resolve an existing candle parquet using the shared alias resolver."""
    path = Path(_candle_cache_path(ticker, timeframe))
    return path if path.exists() else None


def forecast_batch(
    predictor,
    tickers: list[str],
    verbose: bool = VERBOSE,
    *,
    current_closes: dict[str, float] | None = None,
) -> dict[str, pd.DataFrame]:
    """Run one batched Kronos forecast and return ``{ticker: forecast_df}``.

    Candle caches are refreshed independently, so each ticker's last bar can
    land on a slightly different timestamp.  Every forecast is anchored to the
    newest last bar in the batch so all tickers predict the same future bars.
    """
    df_list: list[pd.DataFrame] = []
    x_timestamp_list: list[pd.Series] = []
    used_tickers: list[str] = []

    for ticker in tickers:
        path = _candle_path(ticker, TIMEFRAME)
        if path is None:
            if verbose:
                print(f"Skipping {ticker}: no {TIMEFRAME} candle cache")
            continue

        df = _read_candles(str(path))
        if len(df) < LOOKBACK:
            if verbose:
                print(f"Skipping {ticker}: {len(df)} rows < lookback {LOOKBACK}")
            continue

        if current_closes is not None and len(df) > 0:
            current_closes[ticker] = float(df["close"].iloc[-1])

        # ``predict_batch`` requires every series to have the same history
        # length, so trim each ticker to the hard-coded LOOKBACK window.
        df_list.append(df[["open", "high", "low", "close", "volume"]].iloc[-LOOKBACK:])
        # Use the same US/Eastern timezone as prediction.py: the predictor
        # derives hour/weekday features from these timestamps, and the shared
        # formatter renders them without a second conversion.
        x_timestamp = pd.to_datetime(
            df["datetime"].iloc[-LOOKBACK:], unit="ms", utc=True
        ).dt.tz_convert(_EASTERN_TZ)
        x_timestamp_list.append(x_timestamp)
        used_tickers.append(ticker)

    if not df_list:
        return {}

    # Share one future time axis: anchoring each ticker to its own last bar
    # would scatter the predictions across different timestamps.
    anchor = max(x_timestamp.iloc[-1] for x_timestamp in x_timestamp_list)
    y_timestamp = _future_timestamps(anchor, PRED_LEN, TIMEFRAME)

    predictions = predictor.predict_batch(
        df_list=df_list,
        x_timestamp_list=x_timestamp_list,
        y_timestamp_list=[y_timestamp] * len(df_list),
        pred_len=PRED_LEN,
        T=TEMPERATURE,
        top_p=TOP_P,
        sample_count=SAMPLE_COUNT,
        verbose=verbose,
    )
    return dict(zip(used_tickers, predictions))


def build_cache_entries(
    results: dict[str, pd.DataFrame],
    tickers: list[str],
    current_closes: dict[str, float] | None = None,
) -> dict[str, dict]:
    """Wrap batch predictions in the shape the dashboard caches them.

    Each entry mirrors ``kronos_forecasts_cache[ticker]``:
    ``{"forecast_df": DataFrame, "forecast_summary": dict}``.

    ``current_closes`` carries the last historical close already read by
    :func:`forecast_batch`, avoiding a second parquet read per ticker.
    """
    closes = current_closes or {}
    entries: dict[str, dict] = {}
    for ticker in tickers:
        pred_df = results.get(ticker)
        if pred_df is None or len(pred_df) == 0 or "close" not in pred_df.columns:
            continue

        current_close = closes.get(ticker)
        if current_close is None:
            path = _candle_path(ticker, TIMEFRAME)
            if path is None:
                continue
            history = _read_candles(str(path))
            if len(history) == 0 or "close" not in history.columns:
                continue
            current_close = float(history["close"].iloc[-1])

        predicted_close = float(pred_df["close"].iloc[-1])
        change_pct = (
            (predicted_close - current_close) / current_close * 100.0
            if current_close else 0.0
        )
        entries[ticker] = {
            "forecast_df": pred_df,
            "forecast_summary": {
                "change_pct": change_pct,
                "current_close": current_close,
                "predicted_close": predicted_close,
                "timeframe": TIMEFRAME,
                "lookback": LOOKBACK,
                "pred_len": PRED_LEN,
            },
        }
    return entries


def run_batch(
    tickers: list[str] | None = None,
    predictor=None,
    *,
    refresh: bool = True,
    verbose: bool = VERBOSE,
) -> dict[str, dict]:
    """Refresh the caches, forecast every ticker, and return cache entries.

    This is the single entry point used by both the CLI and the dashboard's
    **All Kronos Forecasts** button.

    Args:
        tickers: Symbols to forecast; defaults to ``ticker_list.json``.
        predictor: Existing KronosPredictor (the dashboard reuses its session
            model); one is loaded via ``initialize_models`` when omitted.
        refresh: Fetch fresh bars for each ticker before reading its parquet.
        verbose: Forwarded to the refresh warnings and the predictor.

    Returns:
        ``{ticker: {"forecast_df": DataFrame, "forecast_summary": dict}}``.
    """
    if tickers is None:
        tickers = load_tickers()
    tickers = [ticker for ticker in tickers if ticker]
    if not tickers:
        return {}

    if refresh:
        refresh_candles(tickers, TIMEFRAME, verbose=verbose)
    if predictor is None:
        predictor = initialize_models()

    current_closes: dict[str, float] = {}
    results = forecast_batch(
        predictor, tickers, verbose=verbose, current_closes=current_closes
    )
    return build_cache_entries(results, tickers, current_closes)


def main() -> None:
    tickers = load_tickers()
    print(f"Refreshing {len(tickers)} ticker(s) for {TIMEFRAME} from Schwab...")
    entries = run_batch(tickers, verbose=VERBOSE)

    for ticker, entry in entries.items():
        print(f"\n=== {ticker} {TIMEFRAME} prediction ===")
        print(format_prediction_output(entry["forecast_df"]).to_string(index=False))


if __name__ == "__main__":
    main()
