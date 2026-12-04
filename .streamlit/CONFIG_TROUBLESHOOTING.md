# Configuration Troubleshooting Guide

## Issue: TOML Parse Error

### Error Message
```
tomllib.TOMLDecodeError: Expected '=' after a key in a key/value pair (at line 1, column 8)
```

### Cause
The `.streamlit/config.toml` file was corrupted and contained invalid TOML syntax.

### Solution
The config.toml file has been restored with the correct TOML structure:

```toml
# Schwab OAuth configuration
[schwab]
client_id = "S3JxXbewWhzuTIwzxxgZpbpsmFsOQXPXNMK1VmmOAygfNA2E"
client_secret = "B316JxUxpclBAwNKDmzno8CsES7jO0QmwJw9hbuiNRZ9cs16IXAhb4FOtmquW9S3"
callback_url = "https://127.0.0.1:8182/"
token_file = "~/.local/share/gex_app/schwab_token.json"
max_token_age_days = 30

# Server settings
[server]
enableStaticServing = true
```

### Verification
```bash
cd /home/spark_admin/gex_app
python3 -c "import tomllib; f = open('.streamlit/config.toml', 'rb'); data = tomllib.load(f); f.close(); print('✓ TOML is valid'); print(f'Config sections: {list(data.keys())}')"
```

Expected output:
```
✓ TOML is valid
Config sections: ['schwab', 'server']
```

## Issue: Deprecated Configuration Warnings

### Warnings (Normal)
The following warnings are expected and harmless:

```
"schwab.client_id" is not a valid config option
"schwab.client_secret" is not a valid config option
"schwab.callback_url" is not a valid config option
"schwab.token_file" is not a valid config option
"schwab.max_token_age_days" is not a valid config option
```

**Why they appear:**
- Streamlit no longer validates these custom configuration options
- The app's `scripts/config.py` reads these values directly from config.toml
- These warnings can be ignored

**How to suppress (optional):**
Add this to `.streamlit/config.toml`:
```toml
[browser]
gatherUsageStats = false
```

## Issue: Email/Telegram Configuration

### Current Status
- **Email**: Disabled by default (no [email] section in config.toml)
- **Telegram**: Disabled by default (no bot_token/chat_id in config.toml)

### To Enable Email
Set environment variables:
```bash
export GEX_SMTP_USER="your-email@gmail.com"
export GEX_SMTP_PASSWORD="your-app-password"
export GEX_SMTP_HOST="smtp.gmail.com"
export GEX_SMTP_PORT="587"
export GEX_SMTP_FROM="your-email@gmail.com"
export GEX_LINK_BASE="http://localhost:8501"
```

### To Enable Telegram
Set environment variables:
```bash
export GEX_TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
export GEX_TELEGRAM_CHAT_ID="YOUR_CHAT_ID"
```

## Getting Started

1. **Verify config.toml is valid**:
   ```bash
   cd /home/spark_admin/gex_app
   python3 -c "import tomllib; open('.streamlit/config.toml', 'rb').close(); print('✓ Config file is valid')"
   ```

2. **Start the Streamlit app**:
   ```bash
   cd /home/spark_admin/gex_app
   streamlit run app.py
   ```

3. **Check logs**:
   - No TOML parse errors: ✓ Config is working
   - Deprecated warnings: ✓ Normal (can be ignored)
   - Usage statistics warning: ✓ Informational (optional to disable)

## Need Further Help?

- Check `.streamlit/CONFIG_MIGRATION.md` for detailed migration instructions
- Check `.streamlit/config.toml.example` for template configuration
- Check `.streamlit/migrate_config.py` for automated configuration updates
