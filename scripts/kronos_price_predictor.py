#!/usr/bin/env python
"""
Kronos Price Movement Prediction Script
Generates Monte Carlo forecasts for 5-minute bars with configurable parameters
"""

import sys
import os
import argparse
import json
import time
from datetime import datetime, timedelta
from pathlib import Path

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd
import numpy as np
import torch
from scripts.model import KronosPredictor, KronosTokenizer, Kronos
from scripts.kronos_forecaster import KronosForecaster

def load_historical_data(parquet_path, lookback=240):
    """
    Load historical OHLCV data from parquet file
    """
    if not os.path.exists(parquet_path):
        raise FileNotFoundError(f"Parquet file not found: {parquet_path}")

    df = pd.read_parquet(parquet_path)

    if len(df) < lookback:
        raise ValueError(f"Insufficient data in parquet file. Required: {lookback}, Found: {len(df)}")

    df = df.tail(lookback)
    return df

def calculate_atr(df, period=14):
    """
    Calculate Average True Range (ATR) for volatility normalization
    """
    df = df.copy()

    # Calculate True Range
    df['high_low'] = df['high'] - df['low']

    df['high_close_prev'] = df['high'] - df['close'].shift(1)
    df['low_close_prev'] = df['low'] - df['close'].shift(1)

    # Take the maximum of the three values
    df['tr'] = df[['high_low', 'high_close_prev', 'low_close_prev']].max(axis=1)

    # Replace zero values with NaN
    df['tr'] = df['tr'].replace(0, np.nan)

    # Forward fill and fill remaining NaN with next valid value
    df['tr'] = df['tr'].ffill()
    df['tr'] = np.where(pd.isna(df['tr']), df['tr'].shift(1), df['tr'])

    # Calculate ATR
    atr = df['tr'].rolling(window=period).mean()
    return atr

def calculate_time_offsets(df, pred_len=6, forecast_duration_minutes=30):
    """
    Calculate timestamp offsets for prediction
    """
    # Get last timestamp from historical data
    if 'datetime' in df.columns:
        last_time = df['datetime'].iloc[-1]
    elif 'timestamp' in df.columns:
        last_time = df['timestamp'].iloc[-1]
    else:
        raise ValueError("DataFrame must contain 'datetime' or 'timestamp' column")

    # Ensure it's a proper datetime object
    if not isinstance(last_time, pd.Timestamp):
        if isinstance(last_time, (int, float)):
            last_time = pd.Timestamp(last_time, unit='ms')
        else:
            last_time = pd.to_datetime(last_time)
    
    if last_time.tz is None:
        last_time = last_time.tz_localize('UTC')

    # Calculate number of 5-minute bars in forecast duration
    forecast_bars = forecast_duration_minutes / 5
    pred_len = int(np.ceil(forecast_bars))

    # Generate prediction timestamps
    y_timestamp = pd.date_range(
        start=last_time + pd.Timedelta(minutes=1),
        periods=pred_len,
        freq='5min'
    )

    return df, y_timestamp

def generate_forecast(
    historical_df,
    y_timestamp,
    pred_len=6,
    sample_count=5,
    temperature=1.0,
    top_p=0.9
):
    """
    Generate Monte Carlo forecast using Kronos model
    """
    print("=" * 60)
    print("Initializing Kronos Forecasting")
    print("=" * 60)

    try:
        with torch.no_grad():
            print(f"\nLoading model from local files...")
            model = Kronos.from_pretrained(
                "./kronos_model",
                force_download=False,
                local_files_only=True
            )
            tokenizer = KronosTokenizer.from_pretrained(
                "./kronos_tokenizer",
                force_download=False,
                local_files_only=True
            )

            # Determine device
            device = "cuda:0" if torch.cuda.is_available() else "cpu"
            print(f"Using device: {device}")

            predictor = KronosPredictor(model, tokenizer, device=device, max_context=512, clip=5)
            forecaster = KronosForecaster()
            forecaster.predictor = predictor

            print(f"\nGenerating {pred_len}-bar forecast with Monte Carlo sampling")
            print(f"Parameters:")
            print(f"  - Sample count: {sample_count}")
            print(f"  - Temperature: {temperature}")
            print(f"  - Top-p: {top_p}")
            print(f"  - Prediction length: {pred_len}")

            start_time = time.time()

            # Prepare input data
            columns = ['open', 'high', 'low', 'close']
            if 'amount' in historical_df.columns:
                columns.append('amount')
            if 'volume' in historical_df.columns:
                columns.append('volume')
            else:
                historical_df['volume'] = 0.0
                historical_df['amount'] = 0.0

            x_df = historical_df[columns].copy()

            # Calculate forecast duration based on prediction length
            forecast_duration_minutes = pred_len * 5  # 5 minutes per bar

            # Handle timestamps
            if 'datetime' not in historical_df.columns:
                historical_df['datetime'] = pd.to_datetime(historical_df.index)

            lookback = len(x_df)
            x_timestamp = historical_df['datetime'].iloc[-lookback:].reset_index(drop=True)

            # Calculate ATR for volatility normalization (14-period)
            atr = calculate_atr(historical_df, period=14)
            current_atr = atr.iloc[-1]
            print(f"  Current ATR(14): ${current_atr:.2f}")

            # Generate forecast
            pred_df, confidence = forecaster.generate_forecast(
                historical_df,
                pred_len=pred_len,
                lookback=lookback,
                sample_count=sample_count,
                temperature=temperature,
                top_p=top_p
            )

            # Calculate normalized price movements
            current_price = historical_df['close'].iloc[-1]

            # Calculate mean forecast (Monte Carlo)
            if isinstance(pred_df, pd.DataFrame) and 'close' in pred_df.columns:
                if isinstance(pred_df['close'], pd.DataFrame):
                    mean_forecast = pred_df['close'].mean(axis=1)
                else:
                    mean_forecast = pred_df['close']
            else:
                mean_forecast = pred_df

            # Handle different forecast formats
            if isinstance(mean_forecast, pd.Series):
                mean_forecast_values = mean_forecast.values.tolist()
                predicted_price_val = float(mean_forecast.iloc[-1])
            elif isinstance(mean_forecast, list):
                mean_forecast_values = mean_forecast
                predicted_price_val = mean_forecast[-1] if mean_forecast else 0.0
            else:
                mean_forecast_values = mean_forecast
                predicted_price_val = float(mean_forecast) if isinstance(mean_forecast, (int, float)) else 0.0

            predicted_price = float(predicted_price_val)
            price_change = predicted_price - current_price
            percent_change = price_change / current_price

            # Normalize by ATR
            normalized_move = price_change / current_atr
            normalized_percent_move = percent_change * (current_atr / current_price)

            elapsed = time.time() - start_time

            print(f"\n✓ Forecast generated in {elapsed:.2f} seconds")
            print(f"  Current price: ${historical_df['close'].iloc[-1]:.2f}")
            print(f"  Predicted price: ${predicted_price_val:.2f}")
            print(f"  Price change: ${price_change:.4f} ({percent_change:.2%})")
            print(f"  ATR(14): ${current_atr:.2f}")
            print(f"  Normalized move: {normalized_move:.2f} ATRs")
            print(f"  Normalized % move: {normalized_percent_move:.2f} ATRs")
            print(f"  Normalized move: {normalized_move:.2f} ATRs")
            print(f"  Normalized % move: {normalized_percent_move:.2f} ATRs")
            print(f"  Confidence: {confidence:.2%}")

            return {
                'current_price': float(historical_df['close'].iloc[-1]),
                'predicted_price': float(predicted_price_val) if isinstance(predicted_price_val, (int, float, str)) and str(predicted_price_val).strip() != '' else 0.0,
                'mean_forecast': mean_forecast_values,
                'confidence': float(confidence),
                'forecast_duration_minutes': forecast_duration_minutes,
                'prediction_bars': pred_len,
                'sample_count': sample_count,
                'elapsed_time': elapsed,
                'atr': float(current_atr),
                'price_change': float(price_change),
                'percent_change': float(percent_change),
                'normalized_move': float(normalized_move),
                'normalized_percent_move': float(normalized_percent_move)
            }

    except Exception as e:
        print(f"\n✗ Error generating forecast: {str(e)}")
        import traceback
        traceback.print_exc()
        return None

def save_results(results, output_path):
    """
    Save forecast results to file
    """
    output_data = {
        'timestamp': datetime.now().isoformat(),
        'results': results
    }

    with open(output_path, 'w') as f:
        json.dump(output_data, f, indent=2)

    print(f"\n✓ Results saved to: {output_path}")

def run_continuous_predictions(parquet_path, interval_minutes=5, **forecast_params):
    """
    Run predictions at regular intervals
    """
    print("=" * 60)
    print("Continuous Prediction Mode")
    print("=" * 60)

    while True:
        try:
            print(f"\n{'='*60}")
            print(f"Starting prediction at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
            print(f"{'='*60}")

            # Load historical data
            historical_df = load_historical_data(parquet_path, lookback=forecast_params.get('lookback', 240))

            # Calculate time offsets
            df, y_timestamp = calculate_time_offsets(
                historical_df,
                pred_len=forecast_params.get('pred_len', 6),
                forecast_duration_minutes=forecast_params.get('forecast_duration_minutes', 30)
            )

            # Generate forecast
            results = generate_forecast(df, y_timestamp, **forecast_params)

            if results:
                output_path = f"forecast_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
                save_results(results, output_path)

            print(f"\nNext prediction in {interval_minutes} minutes...")
            print(f"Press Ctrl+C to stop")

            time.sleep(interval_minutes * 60)

        except KeyboardInterrupt:
            print("\n\nStopping continuous predictions...")
            break
        except Exception as e:
            print(f"\nError in prediction cycle: {str(e)}")
            print(f"Waiting 1 minute before retry...")
            time.sleep(60)

def main():
    parser = argparse.ArgumentParser(description='Generate Kronos price movement predictions')
    parser.add_argument('--parquet', required=True, help='Path to parquet file with OHLCV data')
    parser.add_argument('--forecast-duration', type=int, default=30, help='Forecast duration in minutes')
    parser.add_argument('--sample-count', type=int, default=5, help='Number of Monte Carlo samples')
    parser.add_argument('--temperature', type=float, default=1.0, help='Sampling temperature')
    parser.add_argument('--top-p', type=float, default=0.9, help='Top-p nucleus sampling threshold')
    parser.add_argument('--lookback', type=int, default=240, help='Historical lookback in bars')
    parser.add_argument('--pred-len', type=int, default=6, help='Prediction length in bars')
    parser.add_argument('--output', help='Output file for results (JSON)')
    parser.add_argument('--continuous', action='store_true', help='Run predictions at 5-minute intervals')
    parser.add_argument('--interval', type=int, default=5, help='Interval in minutes for continuous mode')

    args = parser.parse_args()

    forecast_params = {
        'lookback': args.lookback,
        'pred_len': args.pred_len,
        'sample_count': args.sample_count,
        'temperature': args.temperature,
        'top_p': args.top_p,
        'forecast_duration_minutes': args.forecast_duration
    }

    if args.continuous:
        print(f"\nStarting continuous prediction mode")
        print(f"Interval: {args.interval} minutes")
        print(f"Press Ctrl+C to stop\n")

        run_continuous_predictions(
            args.parquet,
            interval_minutes=args.interval,
            **forecast_params
        )
    else:
        historical_df = load_historical_data(args.parquet, lookback=args.lookback)
        df, y_timestamp = calculate_time_offsets(
            historical_df,
            pred_len=args.pred_len,
            forecast_duration_minutes=args.forecast_duration
        )

        results = generate_forecast(
            df,
            y_timestamp,
            pred_len=args.pred_len,
            sample_count=args.sample_count,
            temperature=args.temperature,
            top_p=args.top_p
        )

        if results and args.output:
            save_results(results, args.output)

if __name__ == "__main__":
    main()
