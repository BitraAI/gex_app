import streamlit as st
import pandas as pd
import numpy as np
from scripts.model import KronosPredictor, KronosTokenizer, Kronos
import time
import threading
import torch

@st.cache_resource
def load_kronos_predictor():
    """Load Kronos base model with caching to avoid reloading"""
    try:
        with st.spinner("Loading Kronos base model (102M parameters)..."):
            # Prioritize local files for faster loading
            # Use local paths when local files exist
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
            # Use GPU if available
            device = "cuda" if torch.cuda.is_available() else "cpu"
            predictor = KronosPredictor(model, tokenizer, device=device, max_context=512)
            st.success(f"✓ Kronos base model loaded successfully on {device}")
            return predictor
    except Exception as e:
        st.error(f"Failed to load Kronos: {str(e)}")
        import traceback
        traceback.print_exc()
        return None

class KronosForecaster:
    """Handle Kronos forecasting with async support and error handling"""

    def __init__(self):
        self.predictor = None
        self.forecast_data = None
        self.prediction_error = None
        self.is_generating = False

    def initialize(self):
        """Initialize the Kronos predictor"""
        if self.predictor is None:
            self.predictor = load_kronos_predictor()
        return self.predictor is not None

    def generate_forecast(self, historical_df, pred_len=120, lookback=400, sample_count=1, temperature=1.0, top_p=0.9):
        """Generate forecast with progress tracking and multiple sample paths"""
        if self.is_generating:
            st.warning("Forecast already being generated. Please wait.")
            return None

        # Auto-initialize if predictor is None
        if self.predictor is None:
            if not self.initialize():
                st.error("Kronos predictor not initialized. Please reload.")
                return None

        try:
            self.is_generating = True
            st.info(f"Generating {pred_len}-bar forecast with {sample_count} samples (lookback: {lookback})...")

            start_time = time.time()

             # Prepare input data - include both 'volume' and 'amount' columns if available
            columns = ['open', 'high', 'low', 'close']
            if 'amount' in historical_df.columns:
                columns.append('amount')
            if 'volume' in historical_df.columns:
                columns.append('volume')
            else:
                st.warning("No 'volume' column found in historical data.")

            # Select only required columns for x_df
            x_df = historical_df.loc[:lookback-1, columns]

            # Check for datetime column
            if 'datetime' not in historical_df.columns and 'timestamp' in historical_df.columns:
                x_timestamp = historical_df.loc[:lookback-1, 'timestamp']
            else:
                x_timestamp = historical_df.loc[:lookback-1, 'datetime']

            # Convert to proper datetime object - handle both scalar and array cases
            last_time = x_timestamp.iloc[-1]
            print(f"DEBUG: x_timestamp.iloc[-1] type: {type(last_time)}, value: {last_time}")
            if not isinstance(last_time, pd.Timestamp):
                # Handle timestamps in milliseconds (int64)
                if isinstance(last_time, (int, float)):
                    last_time = pd.Timestamp(last_time, unit='ms')
                else:
                    last_time = pd.to_datetime(last_time)
            else:
                # Already a Timestamp, ensure it's in the correct timezone and format
                if last_time.tz is None:
                    last_time = last_time.tz_localize('UTC')
            
            y_timestamp = pd.date_range(
                start=last_time + pd.Timedelta(minutes=1),
                periods=pred_len,
                freq='1min'
            )

            y_timestamp_series = pd.Series(pd.to_datetime(y_timestamp).values)

            # Ensure x_timestamp is a proper datetime array
            # Convert to pandas Series of Timestamp objects for .dt accessor compatibility
            x_timestamp_series = pd.Series(pd.to_datetime(x_timestamp).values)

            # Generate forecasts with Monte Carlo sampling
            all_forecasts = []
            with st.spinner("Running Monte Carlo sampling with multiple sample paths..."):
                # Monitor GPU memory usage before prediction
                if torch.cuda.is_available():
                    torch.cuda.synchronize()
                    start_mem = torch.cuda.memory_allocated(0) / 1024**2

                # Generate multiple forecasts with different random seeds
                for i in range(sample_count):
                    pred_df = self.predictor.predict(
                        df=x_df,
                        x_timestamp=x_timestamp_series,
                        y_timestamp=y_timestamp_series,
                        pred_len=pred_len,
                        T=temperature,    # Temperature for sampling
                        top_p=top_p,      # Nucleus sampling probability
                        sample_count=1    # Generate one sample per iteration
                    )
                    if pred_df is not None and len(pred_df) > 0:
                        pred_df['sample_id'] = i
                        all_forecasts.append(pred_df)

                # Monitor GPU memory usage after prediction
                if torch.cuda.is_available():
                    torch.cuda.synchronize()
                    end_mem = torch.cuda.memory_allocated(0) / 1024**2
                    used_mem = end_mem - start_mem
                    st.info(f"GPU memory used during prediction: {used_mem:.2f} MB")

                # Combine all forecasts and calculate Monte Carlo mean
                if all_forecasts:
                    combined_df = pd.concat(all_forecasts, ignore_index=True)

                    # Calculate mean forecast for each time step
                    mean_forecast = combined_df.groupby('sample_id').mean().reset_index(drop=True)

                    # Create a representative forecast from the mean
                    pred_df = mean_forecast[['close']].copy()
                    pred_df.columns = ['close']

                    # Store all forecasts for probabilistic calculations
                    self.all_forecasts = all_forecasts
                    self.mean_forecast = pred_df

            # Calculate forecast confidence
            forecast_confidence = self.calculate_confidence(pred_df)

            # Store results
            self.forecast_data = pred_df
            self.prediction_error = None

            elapsed = time.time() - start_time
            st.success(f"✓ Monte Carlo forecast generated in {elapsed:.2f}s with {sample_count} samples")

            return pred_df, forecast_confidence

        except Exception as e:
            self.prediction_error = str(e)
            st.error(f"Forecast generation failed: {str(e)}")
            import traceback
            traceback.print_exc()
            return None, None

        finally:
            self.is_generating = False

    def calculate_confidence(self, pred_df):
        """Calculate forecast confidence metrics using probabilistic approach"""
        if pred_df is None or len(pred_df) == 0:
            return 0.0

        # Calculate volatility as proxy for confidence
        returns = pred_df['close'].pct_change().dropna()
        volatility = returns.std() * np.sqrt(252)  # Annualized

        # Normalize confidence (higher volatility = higher uncertainty)
        base_confidence = max(0.0, min(1.0, 1.0 - min(volatility, 1.0)))

        # Adjust confidence based on forecast horizon and sample size
        horizon_factor = min(1.0, len(pred_df) / 24)  # Normalize for 24-hour horizon
        sample_confidence = base_confidence * horizon_factor

        return sample_confidence

    def get_forecast_summary(self):
        """Get summary statistics for display using probabilistic Monte Carlo approach"""
        if self.forecast_data is None:
            return None

        # Use mean forecast for point estimate calculations
        last_price = self.forecast_data['close'].iloc[-1]
        first_price = self.forecast_data['close'].iloc[0]
        change_pct = (last_price - first_price) / first_price * 100

        # Calculate standard deviation for confidence interval
        std_dev = self.forecast_data['close'].std()

        # Probabilistic Upside Probability: Monte Carlo sampling of all forecast samples
        # Uses the mean forecast but calculates probability based on distribution
        if hasattr(self, 'all_forecasts') and self.all_forecasts:
            # Calculate from all individual sample paths
            sample_upside_count = 0
            total_samples = 0

            for forecast in self.all_forecasts:
                if len(forecast) > 0:
                    total_samples += len(forecast)
                    sample_upside_count += (forecast['close'] > first_price).sum()

            upside_probability = sample_upside_count / total_samples if total_samples > 0 else 0.5
        else:
            # Fallback: use mean forecast distribution
            upside_probability = (self.forecast_data['close'] > first_price).sum() / len(self.forecast_data)

        # Volatility Amplification: probability that predicted volatility will exceed recent historical volatility
        # Uses Monte Carlo variance to measure uncertainty
        if hasattr(self, 'all_forecasts') and self.all_forecasts:
            # Calculate variance across all sample paths to measure uncertainty
            forecast_volatilities = []
            for forecast in self.all_forecasts:
                if len(forecast) > 0:
                    returns = forecast['close'].pct_change().dropna()
                    forecast_volatilities.append(returns.std() * np.sqrt(252))

            historical_vol = np.mean(forecast_volatilities) if forecast_volatilities else self.forecast_data['close'].pct_change().std() * np.sqrt(252)
            forecast_vol = self.forecast_data['close'].std() / first_price * np.sqrt(252)
            volatility_ratio = forecast_vol / historical_vol if historical_vol > 0 else 0
            volatility_amplification = min(1.0, max(0.0, 1.0 - volatility_ratio)) if volatility_ratio > 1 else 1.0
        else:
            # Fallback: use mean forecast volatility
            historical_vol = self.forecast_data['close'].pct_change().std() * np.sqrt(252)
            forecast_vol = self.forecast_data['close'].std() / first_price * np.sqrt(252)
            volatility_ratio = forecast_vol / historical_vol if historical_vol > 0 else 0
            volatility_amplification = min(1.0, max(0.0, 1.0 - volatility_ratio)) if volatility_ratio > 1 else 1.0

        return {
            'last_price': last_price,
            'first_price': first_price,
            'change_pct': change_pct,
            'confidence': self.calculate_confidence(self.forecast_data),
            'volatility': historical_vol,
            'std_dev': std_dev,
            'upside_probability': upside_probability,
            'volatility_amplification': volatility_amplification
        }

    def clear_forecast(self):
        """Clear the current forecast"""
        self.forecast_data = None
        self.prediction_error = None

    def get_default_forecast_summary(self, current_price=0.0):
        """Get a default forecast summary when no actual forecast is available"""
        import numpy as np
        
        # Default values when no forecast data is available
        return {
            'last_price': current_price,
            'first_price': current_price,
            'change_pct': 0.0,
            'confidence': 0.0,
            'volatility': 0.0,
            'std_dev': 0.0,
            'upside_probability': 0.0,
            'volatility_amplification': 0.0
        }
