# Kronos Model Setup Guide

## Overview
The Kronos AI model is now configured to download and store files in the `kronos_model/` folder for easy management.

## Model Details
- **Model**: NeoQuasar/Kronos-base (102M parameters)
- **Tokenizer**: NeoQuasar/Kronos-Tokenizer-base
- **Purpose**: AI-powered time series forecasting for financial data

## Automatic Setup

### First Run
When you first run the app:
1. The model will automatically download to `kronos_model/`
2. The tokenizer will download to `kronos_tokenizer/`
3. Streamlit will cache the loaded predictor in session state
4. Subsequent runs will reuse the cached model

### Model Size
- **Model**: ~400-500 MB (varies by architecture)
- **Tokenizer**: ~50-100 MB
- **Total**: ~500-600 MB

## Directory Structure
```
kronos_model/
├── config.json
├── model.safetensors    # Model weights
│   ├── pytorch_model.bin     # Alternative weights file
│   ├── tokenizer_config.json
│   ├── vocab.txt
│   └── ...
└── README.md                # This file
```

## Manual Setup (Optional)

### Download Manually
```bash
# Download tokenizer
pip install huggingface_hub
hf download NeoQuasar/Kronos-Tokenizer-base --local-dir ./kronos_tokenizer

# Download model
hf download NeoQuasar/Kronos-base --local-dir ./kronos_model
```

### Manual Download via Web Interface
1. Visit: https://huggingface.co/NeoQuasar/Kronos-base
2. Download all files
3. Extract to `kronos_model/`
4. Visit: https://huggingface.co/NeoQuasar/Kronos-Tokenizer-base
5. Download all files
6. Extract to `kronos_tokenizer/`

## GPU Acceleration Setup

### Install PyTorch with CUDA
```bash
# CUDA 13.2 (recommended)
pip install torch torchvision --index-url https://download.pytorch.org/whl/cu132

# CUDA 12.1
pip install torch torchvision --index-url https://download.pytorch.org/whl/cu121
```

### Enable GPU in Code
Edit `scripts/kronos_forecaster.py`:
```python
# Change from:
predictor = KronosPredictor(model, tokenizer, device="cpu", max_context=512)

# To:
predictor = KronosPredictor(model, tokenizer, device="cuda:0", max_context=512)
```

## Performance Comparison

| Device | Speed (Prediction) | Speed (Model Load) |
|--------|-------------------|-------------------|
| CPU | ~2-5 seconds | ~10-20 seconds |
| GPU (CUDA) | ~0.5-2 seconds | ~1-2 seconds |

## Troubleshooting

### Model Not Downloading
```bash
# Check internet connection
ping huggingface.co

# Check disk space (need ~600 MB free)
df -h

# Clear cache and retry
rm -rf ~/.cache/streamlit/
```

### Model Loading Error
```bash
# Verify model files exist
ls -lh kronos_model/
ls -lh kronos_tokenizer/

# Re-download if corrupted
rm -rf ~/.cache/streamlit/
```

### Out of Memory (GPU)
- Reduce `max_context` parameter
- Reduce batch size
- Use CPU for inference if GPU memory is insufficient

## Cache Management

### Check Cache Size
```bash
# Linux/Mac
du -sh ~/.cache/streamlit/

# Windows
(Get-ChildItem "$env:APPDATA\Local\streamlit-cache" -Recurse | Measure-Object -Property Length -Sum).Sum / 1MB
```

### Clear Cache
```bash
# Linux/Mac
rm -rf ~/.cache/streamlit/

# Windows
Remove-Item -Recurse -Force "$env:APPDATA\Local\streamlit-cache"
```

### Force Re-download
```bash
# Delete local models
rm -rf kronos_model/

# Restart app
# Model will re-download automatically
```

## Best Practices

1. **First Run**: Let the model download automatically
2. **GPU**: Enable GPU acceleration for faster inference
3. **Cache**: Keep the model cached for fast session loading
4. **Backup**: Backup the `models/` directory to avoid re-downloads
5. **Network**: Stable internet connection required for initial download

## Model Files Reference

### Model Files (`kronos_model/`)
- **config.json**: Model configuration
- **model.safetensors**: Model weights (recommended)
- **pytorch_model.bin**: Alternative weights (legacy)
- **tokenizer_config.json**: Tokenizer configuration
- **special_tokens_map.json**: Special token mappings

### Tokenizer Files (`kronos_tokenizer/`)
- **tokenizer.json**: Full tokenizer configuration
- **tokenizer_config.json**: Tokenizer settings
- **vocab.json**: Vocabulary
- **merges.txt**: BPE merges
- **special_tokens_map.json**: Special tokens

## Integration

### How It Works
1. App starts → `KronosForecaster.initialize()` called
2. `@st.cache_resource` decorator checks cache
3. If not cached, downloads to `models/` folder
4. Loads model into predictor
5. Cache for future use

### Code Location
- **Model Loading**: `scripts/kronos_forecaster.py` lines 8-22
- **Forecaster Class**: `scripts/kronos_forecaster.py` lines 24-166
- **Integration**: `scripts/app_candlesticks.py` lines 33-36

## Version Information

### Current Version
- **Model**: Kronos-base (NeoQuasar/Kronos-base)
- **Parameters**: 102M
- **Date**: 2024-11-30
- **Status**: Production Ready

### Future Updates
To update the model:
1. Backup current `models/` directory
2. Update model references in code
3. Re-download new model
4. Test thoroughly

## Support
For issues with model loading or performance:
- Check Hugging Face repository: https://huggingface.co/NeoQuasar/Kronos-base
- Review model documentation
- Check PyTorch installation

---

**Status**: ✅ **Model Download Location Configured**  
**Date**: 2024-11-30  
**Location**: `./kronos_model/`  
**Auto-Download**: ✅ Enabled
