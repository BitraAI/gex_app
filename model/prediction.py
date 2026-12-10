import asyncio
import logging
import os
import sys

import pandas as pd

sys.path.append("./")
from model import Kronos, KronosTokenizer, KronosPredictor
from huggingface_hub import snapshot_download

logger = logging.getLogger(__name__)

try:
    from zoneinfo import ZoneInfo
    _EASTERN_TZ = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - fallback for environments without zoneinfo
    import pytz
    _EASTERN_TZ = pytz.timezone("America/New_York")

# Columns the forecaster actually consumes. Candle caches also carry a
# ``symbol`` string column that would otherwise be decoded on every call.
_FORECAST_COLUMNS = ["datetime", "open", "high", "low", "close", "volume"]


# Interval between consecutive bars for each UI timeframe key.
TIMEFRAME_STEPS = {
    "1m": pd.Timedelta(minutes=1),
    "2m": pd.Timedelta(minutes=2),
    "5m": pd.Timedelta(minutes=5),
    "15m": pd.Timedelta(minutes=15),
    "30m": pd.Timedelta(minutes=30),
    "1h": pd.Timedelta(hours=1),
    "4h": pd.Timedelta(hours=4),
    "1d": pd.Timedelta(days=1),
    "1w": pd.Timedelta(weeks=1),
}

# Calendar offsets for timeframes that a fixed Timedelta cannot express.
TIMEFRAME_CALENDAR_STEPS = {
    "1M": pd.DateOffset(months=1),
}


def _get_timeframe(timeframe: str):
    """Return the bar interval for a UI timeframe key (e.g. '5m', '1d')."""
    step = TIMEFRAME_STEPS.get(timeframe)
    if step is None:
        step = TIMEFRAME_CALENDAR_STEPS.get(timeframe)
    if step is None:
        raise ValueError(f"Unsupported timeframe: {timeframe!r}")
    return step


def _future_timestamps(last_timestamp, pred_len: int, timeframe: str):
    """Build future bar timestamps spaced at the selected timeframe's interval."""
    step = _get_timeframe(timeframe)
    if isinstance(step, pd.Timedelta):
        # Fixed intervals: build the whole index in C. ``date_range`` keeps the
        # start's tz. Wrap in a Series because the predictor uses ``.dt``.
        return pd.Series(pd.date_range(start=last_timestamp + step, periods=pred_len, freq=step))
    # Calendar offsets (e.g. '1M') must stay anchored to the original timestamp;
    # ``date_range`` would instead snap to month-end and change the spacing.
    return pd.Series([last_timestamp + step * (i + 1) for i in range(pred_len)])


def forecast_dataframe(df, timeframe, lookback, pred_len, predictor, sample_count=1, temperature=1.0, top_p=0.9, verbose=False):
    """Run Kronos over an OHLCV DataFrame and return the forecast DataFrame.

    Shared by the single-ticker dashboard forecast (``generate_prediction``)
    and the multi-ticker Order Flow refresh, so both always space predicted
    bars and call the model the same way.

    Args:
        df: Historical OHLCV frame containing a ``datetime`` column (epoch ms).
        timeframe: UI timeframe key (e.g. '5m', '1h') controlling bar spacing.
        lookback: Number of trailing bars fed to the model.
        pred_len: Number of future bars to predict.
        predictor: KronosPredictor instance to use (required; there is no
            module-level fallback).
        sample_count / temperature / top_p: Sampling controls.
        verbose: Forwarded to the predictor (progress logging).
    """
    if predictor is None:
        raise ValueError("predictor is required")

    lookback = max(1, min(int(lookback), len(df)))

    # Slice rows first, then select columns: only the lookback window is copied
    # instead of every row, and unrelated cache columns (e.g. ``symbol``) are
    # never materialized. 
    x_df = df[['open', 'high', 'low', 'close','volume']].iloc[-lookback:]

    # Convert the epoch-ms timestamps once and reuse the last historical bar as
    # the anchor for the future timestamps (previously converted twice).
    x_timestamp = pd.to_datetime(df['datetime'].iloc[-lookback:], unit='ms', utc=True)
    y_timestamp = _future_timestamps(x_timestamp.iloc[-1], pred_len, timeframe)

    return predictor.predict(
        df=x_df,
        x_timestamp=x_timestamp,
        y_timestamp=y_timestamp,
        pred_len=pred_len,
        T=temperature,              # Temperature: lower=more deterministic, higher=more creative
        top_p=top_p,                # Nucleus sampling: considers top 90% probability mass
        sample_count=sample_count,  # Ensemble forecasting: average multiple paths
        verbose=verbose,
    )


def format_prediction_output(pred_df):
    """Format prediction DataFrame with readable timestamps.

    Args:
        pred_df: Raw prediction DataFrame with DatetimeIndex

    Returns:
        Formatted DataFrame with string timestamps and missing columns as NaN
    """
    if not isinstance(pred_df.index, pd.DatetimeIndex):
        return pred_df

    # Convert timestamps to US/Eastern for display. The tz is resolved once at
    # module load; a failed conversion falls back to the raw index formatting.
    idx = pred_df.index
    try:
        if idx.tz is None:
            idx = idx.tz_localize('UTC')
        formatted_index = idx.tz_convert(_EASTERN_TZ).strftime('%b %d, %I:%M %p')
    except Exception:
        formatted_index = pred_df.index.strftime('%b %d, %I:%M %p')

    columns = ['open', 'high', 'low', 'close', 'volume']

    # ``reindex`` both selects the known columns and inserts NaN for any that
    # the predictor omitted, in one vectorized pass.
    result_df = pred_df.reindex(columns=columns)
    result_df.insert(0, 'Time', formatted_index.to_numpy())

    return result_df.reset_index(drop=True)


def calculate_expected_return(current_close, predicted_close):
    """Calculate expected percentage return.

    Args:
        current_close (float): Current closing price
        predicted_close (float): Predicted closing price

    Returns:
        float: Expected percentage return as percentage
    """
    if current_close == 0:
        raise ValueError("Current closing price cannot be zero")

    expected_return = (predicted_close - current_close) / current_close * 100
    return expected_return


def calculate_max_drawdown(highs, lows):
    """Calculate maximum drawdown percentage.

    Args:
        highs (pd.Series): Series of high prices
        lows (pd.Series): Series of low prices

    Returns:
        float: Maximum drawdown percentage
    """
    if len(highs) == 0 or len(lows) == 0:
        return 0.0

    max_high = highs.max()
    min_low = lows.min()

    if max_high == 0:
        raise ValueError("Maximum high price cannot be zero")

    max_drawdown = (max_high - min_low) / max_high * 100
    return max_drawdown

    
def calculate_volatility(closes, pred_len):
    """Calculate volatility based on predicted closing prices.

    Args:
        closes (pd.Series): Series of closing prices
        pred_len (int): Number of predictions used

    Returns:
        float: Volatility as percentage
    """
    if len(closes) < 2:
        return 0.0

    # Calculate returns as percentage changes
    returns = closes.pct_change().dropna() * 100

    if len(returns) == 0:
        return 0.0

    # Calculate standard deviation of returns as volatility
    volatility = returns.std()

    return volatility


def _candle_cache_path(ticker: str, timeframe: str) -> str:
    """Resolve ``candles/{ticker}_{timeframe}.parquet``, trying index aliases.

    Index symbols are cached with or without a leading ``$`` depending on the
    writer, so consider the ticker as given, without ``$``, and with ``$``.
    When several exist, use the most recently written file: e.g. both
    ``SPX_5m`` and ``$SPX_5m`` may exist and only one is refreshed.
    """
    canonical = ticker.lstrip("$")
    names = dict.fromkeys((ticker, canonical, f"${canonical}"))
    candidates = [f"./candles/{name}_{timeframe}.parquet" for name in names]
    existing = [path for path in candidates if os.path.exists(path)]
    if existing:
        return max(existing, key=os.path.getmtime)
    return candidates[0]


def _read_candles(parquet_path: str) -> pd.DataFrame:
    """Load only the OHLCV columns the forecaster needs.

    The cache also stores a ``symbol`` string column (and parquet metadata
    columns); skipping them cuts decode work and memory on every forecast.
    Falls back to a full read for an unexpected/older schema.
    """
    try:
        return pd.read_parquet(parquet_path, columns=_FORECAST_COLUMNS)
    except (KeyError, ValueError):
        # Older/unexpected schema (pyarrow raises ValueError/ArrowInvalid for a
        # missing column): fall back to a full read.
        return pd.read_parquet(parquet_path)


def refresh_candles(tickers, timeframe: str, verbose: bool = False) -> None:
    """Fetch the latest bars into the parquet cache right before it is read.

    Uses the app's ``fetch_candles_smart`` (REST fetch + merge + atomic save),
    the same path the candlestick charts use.  Any failure (missing
    config/auth, network) is non-fatal: callers fall back to the existing
    parquet cache.

    Args:
        tickers: One ticker symbol or an iterable of symbols.
        timeframe: UI timeframe key (e.g. '5m').
        verbose: Print refresh warnings/failures to stdout.
    """
    if isinstance(tickers, str):
        tickers = [tickers]
    tickers = list(tickers)

    try:
        from scripts.client import create_client, fetch_candles_smart
    except Exception as exc:
        if verbose:
            print(f"Skipping candle refresh ({exc}); using cached parquet")
        return

    async def _refresh() -> None:
        client = create_client()
        for ticker in tickers:
            try:
                await fetch_candles_smart(client, ticker, timeframe)
            except Exception as exc:
                if verbose:
                    print(f"Warning: could not refresh {ticker} {timeframe}: {exc}")

    try:
        asyncio.run(_refresh())
    except Exception as exc:
        if verbose:
            print(f"Skipping candle refresh ({exc}); using cached parquet")


def generate_prediction(ticker, timeframe, lookback=400, pred_len=120, temperature=1.0, top_p=0.9, sample_count=1, verbose=False, *, predictor):
    """
    Generate Kronos prediction for a given ticker.

    Args:
        ticker (str): Ticker symbol (e.g., 'SPY', 'AAPL', 'TSLA')
        timeframe (str): Chart timeframe (e.g. '1m', '5m', '1h', '1d'); selects
            both the parquet file and the spacing of the predicted bars.
        lookback (int): Number of historical periods to use (default: 400)
        pred_len (int): Number of predictions to generate (default: 120)
        temperature (float): Sampling temperature for the predictor (default: 1.0)
        top_p (float): Nucleus sampling top_p for the predictor (default: 0.9)
        sample_count (int): Number of sampled paths averaged per forecast
            (default: 1).
        verbose (bool): Print the forecast table/summary to stdout (CLI use).
            When run from the dashboard this is off — the UI renders results
            itself and printing large DataFrames only bloats the server log.
        predictor (KronosPredictor): Predictor instance to use (required;
            there is no module-level fallback).

    Returns:
        tuple: (pred_df, formatted_df, expected_return, max_drawdown, volatility)
            - pred_df: Prediction DataFrame
            - formatted_df: Formatted prediction DataFrame with timestamps
            - expected_return: Expected percentage return
            - max_drawdown: Max drawdown percentage
            - volatility: Volatility based on predicted closes
    """
    _say = print if verbose else (lambda *args, **kwargs: None)
    try:
        # Refresh the parquet cache immediately before reading it, using the
        # same REST path as the charts.  If the refresh fails the cached file
        # is used as-is.
        refresh_candles(ticker, timeframe, verbose=verbose)

        # Load historical data based on selected timeframe
        parquet_path = _candle_cache_path(ticker, timeframe)
        df = _read_candles(parquet_path)

        # Generate Prediction
        pred_df = forecast_dataframe(
            df, timeframe, lookback, pred_len,
            predictor=predictor,
            sample_count=sample_count,
            temperature=temperature, top_p=top_p, verbose=verbose,
        )

        # Format output
        formatted_df = format_prediction_output(pred_df)
        _say(formatted_df)

        # Calculate expected return
        current_close = df['close'].iloc[-1]
        predicted_close = pred_df['close'].iloc[-1] if 'close' in pred_df.columns else None

        expected_return = None
        if predicted_close is not None:
            expected_return = calculate_expected_return(current_close, predicted_close)
            _say(f"\n{'='*50}")
            _say(f"Current Price: ${current_close:.2f}")
            _say(f"Predicted Price: ${predicted_close:.2f}")
            _say(f"Expected Return: {expected_return:.2f}%")
            if expected_return > 0:
                _say("Prediction suggests: Bullish outlook")
            elif expected_return < 0:
                _say("Prediction suggests: Bearish outlook")
            else:
                _say("Prediction suggests: Neutral outlook")
        else:
            _say("\nWarning: Could not calculate expected return (missing predicted close)")

        # Calculate max drawdown
        max_drawdown = None
        if 'high' in pred_df.columns and 'low' in pred_df.columns:
            try:
                max_drawdown = calculate_max_drawdown(pred_df['high'], pred_df['low'])
                _say(f"Maximum Drawdown: {max_drawdown:.2f}%")
            except Exception as e:
                _say(f"\nWarning: Could not calculate max drawdown ({str(e)})")
        else:
            _say("\nWarning: Could not calculate max drawdown (missing high/low data)")

        # Calculate volatility
        volatility = None
        if 'close' in pred_df.columns:
            try:
                volatility = calculate_volatility(pred_df['close'], pred_len)
                _say(f"Volatility: {volatility:.2f}%")
                _say(f"{'='*50}")
            except Exception as e:
                _say(f"\nWarning: Could not calculate volatility ({str(e)})")
        else:
            _say("\nWarning: Could not calculate volatility (missing close data)")

        return pred_df, formatted_df, expected_return, max_drawdown, volatility

    except Exception as e:
        logger.debug("Error generating prediction for %s: %s", ticker, e)
        raise


# Initialize models once at startup
def initialize_models():
    """Download and load models and tokenizer if not already present."""
    tokenizer_path = './model/kronos_tokenizer'
    model_path = './model/kronos_model'

    os.makedirs(tokenizer_path, exist_ok=True)
    os.makedirs(model_path, exist_ok=True)

    if not os.path.exists(os.path.join(tokenizer_path, 'model.safetensors')):
        print('Downloading tokenizer from NeoQuasar/Kronos-Tokenizer-base...')
        snapshot_download(repo_id='NeoQuasar/Kronos-Tokenizer-base', local_dir=tokenizer_path)

    if not os.path.exists(os.path.join(model_path, 'model.safetensors')):
        print('Downloading model from NeoQuasar/Kronos-base...')
        snapshot_download(repo_id='NeoQuasar/Kronos-base', local_dir=model_path)

    # Load Model and Tokenizer
    tokenizer = KronosTokenizer.from_pretrained('./model/kronos_tokenizer')
    model = Kronos.from_pretrained('./model/kronos_model')

    # Instantiate the Predictor (GPU when available, otherwise CPU)
    try:
        import torch
        device = "cuda:0" if torch.cuda.is_available() else "cpu"
    except Exception:
        device = "cpu"

    return KronosPredictor(model, tokenizer, device=device, max_context=512)


if __name__ == "__main__":
    # Get ticker, timeframe, lookback, and pred_len from command line or use defaults
    ticker = sys.argv[1] if len(sys.argv) > 1 else 'SPY'
    timeframe = sys.argv[2] if len(sys.argv) > 2 else '5m'
    lookback = int(sys.argv[3]) if len(sys.argv) > 3 else 400
    pred_len = int(sys.argv[4]) if len(sys.argv) > 4 else 120
    print(f"Generating prediction for {ticker} ({timeframe})...")

    # Initialize the model and generate prediction
    pred_df, formatted_df, expected_return, max_drawdown, volatility = generate_prediction(
        ticker, timeframe, lookback, pred_len, verbose=True, predictor=initialize_models()
    )

