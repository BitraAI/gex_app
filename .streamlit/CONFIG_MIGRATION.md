# Streamlit Configuration Migration Guide

## Deprecated Options Removed

The following configuration options have been removed from `.streamlit/config.toml` due to Streamlit API changes:

### Removed Options
1. **All `[email]` options**: `smtp_host`, `smtp_port`, `smtp_user`, `smtp_password`, `from_addr`, `use_ssl`, `link_base`, `operator_addr`
2. **`[telegram]` options**: `bot_token`, `chat_id` (use environment variables instead)

## How to Configure These Options

### Email Configuration

The `[email]` section has been **completely removed** from config.toml. The app uses default values from `scripts/config.py`:

- **SMTP_HOST**: Empty (email disabled by default)
- **SMTP_PORT**: 587
- **SMTP_USER**: Empty
- **SMTP_PASSWORD**: Empty
- **SMTP_FROM**: `gex_app@localhost`
- **SMTP_USE_SSL**: False (unless port 465 is configured)
- **LINK_BASE**: `http://localhost:8501`

**To enable email:**
```bash
# Set environment variables (recommended)
export GEX_SMTP_USER="your-email@gmail.com"
export GEX_SMTP_PASSWORD="your-app-password"
export GEX_SMTP_HOST="smtp.gmail.com"
export GEX_SMTP_PORT="587"
export GEX_SMTP_FROM="your-email@gmail.com"
export GEX_LINK_BASE="http://localhost:8501"

# Or use Python environment
python3 -m streamlit run app.py --env.file .streamlit/env.local
```

**For SSL/TLS:**
- Use `smtp_port = 465` for SSL, or `smtp_port = 587` for TLS
- Streamlit no longer reads these options from config

### Telegram Configuration

Telegram configuration is now done via **environment variables**.

#### Set Environment Variables
```bash
# For bash
export GEX_TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
export GEX_TELEGRAM_CHAT_ID="YOUR_CHAT_ID"

# For zsh
export GEX_TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
export GEX_TELEGRAM_CHAT_ID="YOUR_CHAT_ID"

# For Windows PowerShell
$env:GEX_TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
$env:GEX_TELEGRAM_CHAT_ID="YOUR_CHAT_ID"

# For Windows CMD
set GEX_TELEGRAM_BOT_TOKEN=YOUR_BOT_TOKEN
set GEX_TELEGRAM_CHAT_ID=YOUR_CHAT_ID
```

#### Add to Streamlit Secrets (Recommended)
Create a `.streamlit/secrets.toml` file:
```toml
[telegram]
bot_token = "YOUR_BOT_TOKEN"
chat_id = "YOUR_CHAT_ID"
```

Then access via Streamlit secrets:
```python
import streamlit as st

bot_token = st.secrets.telegram.bot_token
chat_id = st.secrets.telegram.chat_id
```

## Why These Changes?

Streamlit regularly updates its API to improve security and flexibility. These configuration options were removed because:

1. **Security**: Environment variables are more secure than config file storage
2. **Simplicity**: Configuration is now managed through environment variables and secrets
3. **Flexibility**: Different configurations can be used for development, staging, and production
4. **No breaking changes**: The app's `scripts/config.py` has fallback defaults

## Need Help?

- [Streamlit Telegram Integration Docs](https://docs.streamlit.io/library/advanced-features/telegram-integration)
- [Streamlit Secrets Management](https://docs.streamlit.io/library/advanced-features/secret-management)
- [Environment Variables in Streamlit](https://docs.streamlit.io/library/advanced-features/environment-variables)

## Example Complete Configuration

Here's a complete example of a working `.streamlit/config.toml`:

```toml
# Schwab OAuth configuration
[schwab]
client_id = "YOUR_CLIENT_ID"
client_secret = "YOUR_CLIENT_SECRET"
callback_url = "https://127.0.0.1:8182/"
token_file = "~/.local/share/gex_app/schwab_token.json"
max_token_age_days = 30

# Server settings
[server]
enableStaticServing = true
```

**Environment variables to set:**
```bash
export GEX_TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
export GEX_TELEGRAM_CHAT_ID="YOUR_CHAT_ID"
export GEX_SMTP_USER="your-email@gmail.com"  # optional
export GEX_SMTP_PASSWORD="your-app-password"  # optional
```

## Migration Checklist

- [ ] Remove entire `[email]` section from config.toml
- [ ] Remove `telegram.bot_token` from config.toml
- [ ] Remove `telegram.chat_id` from config.toml
- [ ] Remove `email.use_ssl` from config.toml (already done)
- [ ] Remove `email.link_base` from config.toml (already done)
- [ ] Add environment variables for Telegram
- [ ] Optionally add environment variables for email
- [ ] Restart Streamlit to apply changes
