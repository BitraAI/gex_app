import pandas as pd
import sys, os
import logging

sys.path.append("./")
from model import Kronos, KronosTokenizer, KronosPredictor
from huggingface_hub import snapshot_download

logger = logging.getLogger(__name__)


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


def _timeframe_step(timeframe: str):
    """Return the bar interval for a UI timeframe key (e.g. '5m', '1d')."""
    step = TIMEFRAME_STEPS.get(timeframe)
    if step is None:
        step = TIMEFRAME_CALENDAR_STEPS.get(timeframe)
    if step is None:
        raise ValueError(f"Unsupported timeframe: {timeframe!r}")
    return step


def _future_timestamps(last_timestamp, pred_len: int, timeframe: str):
    """Build future bar timestamps spaced at the selected timeframe's interval."""
    step = _timeframe_step(timeframe)
    return pd.Series(
        [last_timestamp + step * (i + 1) for i in range(pred_len)],
        dtype='datetime64[ns]',
    )


def forecast_dataframe(df, timeframe, lookback, pred_len, predictor_obj=None,
                       sample_count=1, temperature=1.0, top_p=0.9,
                       verbose=False):
    """Run Kronos over an OHLCV DataFrame and return the forecast DataFrame.

    Shared by the single-ticker dashboard forecast (``generate_prediction``)
    and the multi-ticker Order Flow refresh, so both always space predicted
    bars and call the model the same way.

    Args:
        df: Historical OHLCV frame containing a ``datetime`` column (epoch ms).
        timeframe: UI timeframe key (e.g. '5m', '1h') controlling bar spacing.
        lookback: Number of trailing bars fed to the model.
        pred_len: Number of future bars to predict.
        predictor_obj: KronosPredictor to use; defaults to the module-level one.
        sample_count / temperature / top_p: Sampling controls.
        verbose: Forwarded to the predictor (progress logging).
    """
    model = predictor_obj if predictor_obj is not None else globals().get("predictor")
    if model is None:
        raise RuntimeError("Kronos predictor is not initialized")

    lookback = max(1, min(int(lookback), len(df)))
    x_df = df[['open', 'high', 'low', 'close', 'volume']].iloc[-lookback:]
    x_timestamp = df['datetime'].iloc[-lookback:]

    last_timestamp = pd.Timestamp(df['datetime'].iloc[-1], unit='ms')
    future_timestamps = _future_timestamps(last_timestamp, pred_len, timeframe)

    return model.predict(
        df=x_df,
        x_timestamp=pd.to_datetime(x_timestamp, unit='ms', utc=True),
        y_timestamp=pd.to_datetime(future_timestamps, unit='ns', utc=True),
        pred_len=pred_len,
        T=temperature,
        top_p=top_p,
        sample_count=sample_count,
        verbose=verbose,
    )


def format_prediction_output(pred_df):
    """Format prediction DataFrame with readable timestamps.

    Args:
        pred_df: Raw prediction DataFrame with DatetimeIndex

    Returns:
        Formatted DataFrame with string timestamps and None for missing values
    """
    if not isinstance(pred_df.index, pd.DatetimeIndex):
        return pred_df

    # Convert timestamps to US/Eastern for display
    idx = pred_df.index
    try:
        if idx.tz is None:
            idx = idx.tz_localize('UTC')
        # Use zoneinfo for America/New_York
        try:
            from zoneinfo import ZoneInfo
            eastern = idx.tz_convert(ZoneInfo('America/New_York'))
        except Exception:
            # Fallback to pytz if zoneinfo unavailable
            import pytz
            eastern = idx.tz_convert(pytz.timezone('America/New_York'))
        formatted_index = eastern.strftime('%b %d, %I:%M %p')
    except Exception:
        # Fallback to original formatting if conversion fails
        formatted_index = pred_df.index.strftime('%b %d, %I:%M %p')

    # Get available columns, provide None for missing ones
    columns = ['open', 'high', 'low', 'close', 'volume']
    result_data = {}

    for col in columns:
        if col in pred_df.columns:
            result_data[col] = pred_df[col]
        else:
            result_data[col] = pd.Series([None] * len(pred_df))

    result_df = pd.DataFrame({
        'Time': formatted_index,
        **result_data
    }).reset_index(drop=True)

    return result_df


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

def generate_prediction(ticker, timeframe, lookback=240, pred_len=6, verbose=False):
    """
    Generate Kronos prediction for a given ticker.

    Args:
        ticker (str): Ticker symbol (e.g., 'SPY', 'AAPL', 'TSLA')
        timeframe (str): Chart timeframe (e.g. '1m', '5m', '1h', '1d'); selects
            both the parquet file and the spacing of the predicted bars.
        lookback (int): Number of historical periods to use (default: 240)
        pred_len (int): Number of predictions to generate (default: 6)
        verbose (bool): Print the forecast table/summary to stdout (CLI use).
            When run from the dashboard this is off — the UI renders results
            itself and printing large DataFrames only bloats the server log.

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
        # Load historical data based on selected timeframe
        parquet_path = f"./candles/{ticker}_{timeframe}.parquet"
        df = pd.read_parquet(parquet_path)

        # Generate Prediction
        pred_df = forecast_dataframe(
            df, timeframe, lookback, pred_len, verbose=verbose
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

    # Instantiate Predictor (GPU when available, otherwise CPU)
    try:
        import torch
        device = "cuda:0" if torch.cuda.is_available() else "cpu"
    except Exception:
        device = "cpu"

    global predictor
    predictor = KronosPredictor(model, tokenizer, device=device, max_context=512)

    return predictor


if __name__ == "__main__":
    # Get ticker, timeframe, lookback, and pred_len from command line or use defaults
    ticker = sys.argv[1] if len(sys.argv) > 1 else 'SPY'
    timeframe = sys.argv[2] if len(sys.argv) > 2 else '5m'
    lookback = int(sys.argv[3]) if len(sys.argv) > 3 else 240
    pred_len = int(sys.argv[4]) if len(sys.argv) > 4 else 12
    print(f"Generating prediction for {ticker} ({timeframe})...")

    # Initialize models once
    predictor = initialize_models()

    # Generate prediction
    pred_df, formatted_df, expected_return, max_drawdown, volatility = generate_prediction(
        ticker, timeframe, lookback, pred_len, verbose=True
    )

