import pandas as pd
import matplotlib.pyplot as plt
import sys
sys.path.append("../")
from model import Kronos, KronosTokenizer, KronosPredictor
from huggingface_hub import snapshot_download
import os


def plot_prediction(kline_df, pred_df):
    pred_df.index = kline_df.index[-pred_df.shape[0]:]
    sr_close = kline_df['close']
    sr_pred_close = pred_df['close']
    sr_close.name = 'Ground Truth'
    sr_pred_close.name = "Prediction"

    sr_volume = kline_df['volume']
    sr_pred_volume = pred_df['volume']
    sr_volume.name = 'Ground Truth'
    sr_pred_volume.name = "Prediction"

    close_df = pd.concat([sr_close, sr_pred_close], axis=1)
    volume_df = pd.concat([sr_volume, sr_pred_volume], axis=1)

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(8, 6), sharex=True)

    ax1.plot(close_df['Ground Truth'], label='Ground Truth', color='blue', linewidth=1.5)
    ax1.plot(close_df['Prediction'], label='Prediction', color='red', linewidth=1.5)
    ax1.set_ylabel('Close Price', fontsize=14)
    ax1.legend(loc='lower left', fontsize=12)
    ax1.grid(True)

    ax2.plot(volume_df['Ground Truth'], label='Ground Truth', color='blue', linewidth=1.5)
    ax2.plot(volume_df['Prediction'], label='Prediction', color='red', linewidth=1.5)
    ax2.set_ylabel('Volume', fontsize=14)
    ax2.legend(loc='upper left', fontsize=12)
    ax2.grid(True)

    plt.tight_layout()
    plt.show()


# 1. Download models if not exist locally
tokenizer_path = '/home/spark_admin/gex_app/model/kronos_tokenizer'
model_path = '/home/spark_admin/gex_app/model/kronos_model'

os.makedirs(tokenizer_path, exist_ok=True)
os.makedirs(model_path, exist_ok=True)

if not os.path.exists(os.path.join(tokenizer_path, 'model.safetensors')):
    print(f'Downloading tokenizer from NeoQuasar/Kronos-Tokenizer-base...')
    snapshot_download(repo_id='NeoQuasar/Kronos-Tokenizer-base', local_dir=tokenizer_path)

if not os.path.exists(os.path.join(model_path, 'model.safetensors')):
    print(f'Downloading model from NeoQuasar/Kronos-base...')
    snapshot_download(repo_id='NeoQuasar/Kronos-base', local_dir=model_path)

# 2. Load Model and Tokenizer
tokenizer = KronosTokenizer.from_pretrained(tokenizer_path)
model = Kronos.from_pretrained(model_path)

# 3. Instantiate Predictor
predictor = KronosPredictor(model, tokenizer, device="cuda:0", max_context=512)

# 3. Prepare Input Data
df = pd.read_parquet("/home/spark_admin/.local/share/gex_app/candles/SPY_5m.parquet")

lookback = 240
pred_len = 6

x_df = df[['open', 'high', 'low', 'close', 'volume']].iloc[-lookback:]
x_timestamp = df['datetime'].iloc[-lookback:]
last_timestamp = df['datetime'].iloc[-1:]
y_timestamp = df['datetime'].iloc[-1:pred_len]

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

print(df.iloc[-10:])
print(pred_df.iloc[-10:])
