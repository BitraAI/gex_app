#!/usr/bin/env python
"""
Generate mock OHLCV parquet data for testing Kronos predictions
"""

import pandas as pd
import numpy as np
from datetime import datetime, timedelta

def generate_mock_data(parquet_path, num_bars=300, start_price=100.0, volatility=0.001):
    """
    Generate mock OHLCV data for testing

    Args:
        parquet_path: Output file path
        num_bars: Total number of bars to generate
        start_price: Starting price
        volatility: Price volatility per bar
    """
    print(f"Generating mock data: {parquet_path}")

    dates = pd.date_range(
        start=datetime.now() - timedelta(minutes=num_bars*5),
        periods=num_bars,
        freq='5min'
    )

    np.random.seed(42)
    prices = np.zeros(num_bars)
    prices[0] = start_price

    for i in range(1, num_bars):
        change = prices[i-1] * volatility * np.random.normal()
        prices[i] = max(prices[i-1] + change, 0.01)

    data = {
        'datetime': dates[:-1],
        'open': prices[:-1],
        'high': np.maximum(prices[:-1], prices[1:]) + abs(change * np.random.random()),
        'low': np.minimum(prices[:-1], prices[1:]) - abs(change * np.random.random()),
        'close': prices[1:],
        'volume': np.random.uniform(1000, 10000, num_bars-1),
        'amount': np.random.uniform(100000, 1000000, num_bars-1)
    }

    df = pd.DataFrame(data)
    df = df.set_index('datetime')
    df = df.reset_index(drop=False)  # Keep datetime as a regular column

    df.to_parquet(parquet_path)
    print(f"✓ Generated {len(df)} bars of mock data")
    print(f"  Price range: ${df['close'].min():.2f} - ${df['close'].max():.2f}")
    print(f"  Current price: ${df['close'].iloc[-1]:.2f}")

    return df

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description='Generate mock parquet data for testing')
    parser.add_argument('--output', default='data/mock_data.parquet', help='Output parquet file path')
    parser.add_argument('--num-bars', type=int, default=300, help='Number of bars to generate')

    args = parser.parse_args()

    generate_mock_data(args.output, num_bars=args.num_bars)
    print(f"\nMock data generated successfully!")
    print(f"Use with: python scripts/run_prediction.py --parquet {args.output}")
