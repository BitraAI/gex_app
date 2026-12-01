#!/usr/bin/env python
"""
Quick start script for Kronos price movement predictions with your specified parameters
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.kronos_price_predictor import (
    load_historical_data,
    calculate_time_offsets,
    generate_forecast,
    save_results
)
import pandas as pd

def run_prediction_with_your_params(parquet_path, output_path="prediction_results.json"):
    """
    Run prediction with your specified parameters:
    - Model: Kronos-base
    - Timeframe: 5 minutes
    - Historical Lookback: 240 bars (2 hours)
    - Prediction length: 6 bars
    - Forecast duration: 30 minutes
    - Prediction Target: close price
    - Sampling temperature: 1.0
    - Top-p: 0.9
    - Sample count: 5
    - The mean of multiple Monte Carlo sampling
    """

    print("=" * 70)
    print("KRONOS PRICE MOVEMENT PREDICTION")
    print("=" * 70)
    print("\nConfiguration:")
    print(f"  Model: Kronos-base")
    print(f"  Timeframe: 5-minute bars")
    print(f"  Historical Lookback: 240 bars (2 hours)")
    print(f"  Prediction length: 6 bars")
    print(f"  Forecast duration: 30 minutes")
    print(f"  Prediction Target: Close price")
    print(f"  Sampling temperature: 1.0")
    print(f"  Top-p: 0.9")
    print(f"  Sample count: 5")
    print(f"  Monte Carlo: Mean of 5 samples")
    print("=" * 70)

    # Load historical data
    print(f"\nLoading historical data from: {parquet_path}")
    lookback = 240
    historical_df = load_historical_data(parquet_path, lookback=lookback)

    print(f"✓ Loaded {len(historical_df)} bars of historical data")
    print(f"  Current price: ${historical_df['close'].iloc[-1]:.2f}")
    if 'datetime' in historical_df.columns:
        print(f"  Date range: {historical_df['datetime'].iloc[0]} to {historical_df['datetime'].iloc[-1]}")
    else:
        print(f"  Date range: Index from {historical_df.index[0]} to {historical_df.index[-1]}")

    # Calculate time offsets
    pred_len = 6
    forecast_duration_minutes = 30

    print(f"\nGenerating forecast for {forecast_duration_minutes} minutes...")
    df, y_timestamp = calculate_time_offsets(
        historical_df,
        pred_len=pred_len,
        forecast_duration_minutes=forecast_duration_minutes
    )

    print(f"✓ Prediction timestamps generated: {len(y_timestamp)} bars")
    print(f"  Starting from: {y_timestamp[0]}")

    # Generate forecast with specified parameters
    temperature = 1.0
    top_p = 0.9
    sample_count = 5

    results = generate_forecast(
        historical_df,
        y_timestamp,
        pred_len=pred_len,
        sample_count=sample_count,
        temperature=temperature,
        top_p=top_p
    )

    if results:
        # Calculate Monte Carlo mean for display
        print("\n" + "=" * 70)
        print("PREDICTION RESULTS")
        print("=" * 70)

        current_price = results['current_price']
        predicted_price = results['predicted_price']
        confidence = results['confidence']
        forecast_bars = results['prediction_bars']

        print(f"\nCurrent Price: ${current_price:.4f}")
        print(f"Predicted Price: ${predicted_price:.4f}")
        print(f"Change: ${predicted_price - current_price:.4f}")
        print(f"Percent Change: {((predicted_price - current_price) / current_price * 100):.2f}%")
        print(f"Confidence: {confidence:.2%}")

        print(f"\n{forecast_bars}-Bar Forecast (30 minutes):")
        for i, price in enumerate(results['mean_forecast']):
            print(f"  Bar {i+1}: ${price:.4f}")

        # Save results
        save_results(results, output_path)
        print(f"\n✓ Results saved to: {output_path}")
    else:
        print("\n✗ Forecast generation failed")

    return results

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description='Run Kronos prediction with specified parameters')
    parser.add_argument('--parquet', required=True, help='Path to parquet file')
    parser.add_argument('--output', default='prediction_results.json', help='Output file path')

    args = parser.parse_args()

    run_prediction_with_your_params(args.parquet, args.output)
