import pandas as pd
import matplotlib.pyplot as plt
import sys, os
sys.path.append("./")
from model import Kronos, KronosTokenizer, KronosPredictor
from huggingface_hub import snapshot_download


def plot_prediction(kline_df, pred_df):
    pred_df.index = kline_df.index[-pred_df.shape[0]:]
    
    fig, ax = plt.subplots(figsize=(12, 6))
    
    times = kline_df.index[-pred_df.shape[0]:]
    opens = kline_df['open'].iloc[-pred_df.shape[0]:].values
    highs = kline_df['high'].iloc[-pred_df.shape[0]:].values
    lows = kline_df['low'].iloc[-pred_df.shape[0]:].values
    closes = kline_df['close'].iloc[-pred_df.shape[0]:].values
    
    pred_times = pred_df['datetime']
    pred_closes = pred_df['close'].values
    
    width = 0.6
    width2 = 0.1
    for i in range(len(times)):
        ax.add_patch(plt.Rectangle((times[i].timestamp() - width/2, lows[i]), width, highs[i] - lows[i], 
                                  facecolor='gray' if closes[i] >= opens[i] else 'white', 
                                  edgecolor='black'))
    
    ax.plot(pred_times, pred_closes, label='Prediction', color='red', linewidth=2)
    
    ax.set_ylabel('Close Price', fontsize=14)
    ax.legend(loc='upper left', fontsize=12)
    ax.grid(True)
    
    ax.set_title(f'Kronos Prediction: {pred_closes[-1]:.2f}', fontsize=16)
    
    plt.tight_layout()
    plt.show()

# 1. Download models if not exist locally
tokenizer_path = './model/kronos_tokenizer'
model_path = './model/kronos_model'

os.makedirs(tokenizer_path, exist_ok=True)
os.makedirs(model_path, exist_ok=True)

if not os.path.exists(os.path.join(tokenizer_path, 'model.safetensors')):
    print(f'Downloading tokenizer from NeoQuasar/Kronos-Tokenizer-base...')
    snapshot_download(repo_id='NeoQuasar/Kronos-Tokenizer-base', local_dir=tokenizer_path)

if not os.path.exists(os.path.join(model_path, 'model.safetensors')):
    print(f'Downloading model from NeoQuasar/Kronos-base...')
    snapshot_download(repo_id='NeoQuasar/Kronos-base', local_dir=model_path)

# 2. Load Model and Tokenizer
tokenizer = KronosTokenizer.from_pretrained('./model/kronos_tokenizer')
model = Kronos.from_pretrained('./model/kronos_model')

# 3. Instantiate Predictor
predictor = KronosPredictor(model, tokenizer, device="cuda:0", max_context=512)


def generate_prediction(ticker='SPY'):
    """
    Generate Kronos prediction for a given ticker.
    
    Args:
        ticker (str): Ticker symbol (e.g., 'SPY', 'AAPL', 'TSLA')
    
    Returns:
        pred_df: Prediction DataFrame
    """
    # 4. Prepare Input Data - Read parquet file for the selected ticker
    parquet_path = f"./candles/{ticker}_5m.parquet"
    df = pd.read_parquet(parquet_path)
    df['datetime'] = pd.to_datetime(df['datetime'], unit='ms')
    df['datetime'] = df['datetime'].dt.tz_localize('UTC').dt.tz_convert('US/Eastern')
    
    lookback = 240
    pred_len = 6
    
    x_df = df[['open', 'high', 'low', 'close', 'volume']].iloc[-lookback:]
    x_timestamp = df['datetime'].iloc[-lookback:]
    last_timestamp = df['datetime'].iloc[-1]
    # x_symbol = df['symbol'].iloc[-1]
    
    # Generate future timestamps
    y_timestamp = pd.date_range(
        start=last_timestamp + pd.Timedelta(minutes=5),
        periods=pred_len,
        freq='5min',
        tz='US/Eastern'
    )
    
    pred_df = predictor.predict(
        df=x_df,
        x_timestamp=x_timestamp,
        y_timestamp=y_timestamp,
        pred_len=pred_len,
        T=1.0,
        top_p=0.9,
        sample_count=1,
        verbose=True
    )
    
    print(pred_df[['close']].to_numpy().reshape(1, -1))
    return pred_df


if __name__ == "__main__":
    # Get ticker from command line or use default
    import sys
    ticker = sys.argv[1] if len(sys.argv) > 1 else 'SPY'
    print(f"Generating prediction for {ticker}...")
    generate_prediction(ticker)
