# Kronos Model Directory

This directory contains the Kronos AI model files.

## Model Information
- **Model Name**: NeoQuasar/Kronos-base
- **Parameters**: 102M
- **Tokenizer**: Kronos-Tokenizer-base
- **Purpose**: Time series forecasting for financial data

## Directory Structure
```
models/
├── kronos_tokenizer/    # Contains tokenizer configuration and files
└── kronos_model/        # Contains model weights and configuration
```

## Model Loading
The model is automatically loaded by the `KronosForecaster` class in `scripts/kronos_forecaster.py`.

## Cache Location
If you need to manually manage the cache, the model is stored in:
- **Linux/Mac**: `~/.cache/streamlit/`
- **Windows**: `%APPDATA%\Local\streamlit-cache\`

## Clearing Cache
To clear the model cache:
```bash
# Linux/Mac
rm -rf ~/.cache/streamlit/

# Windows
Remove-Item -Recurse -Force "$env:APPDATA\Local\streamlit-cache"
```

## GPU Acceleration
To enable GPU acceleration, change `device="cpu"` to `device="cuda:0"` in `scripts/kronos_forecaster.py`.
