# Streamlit Configuration Migration Guide

## Deprecated Options Removed

The following configuration options have been removed from `.streamlit/config.toml` due to Streamlit API changes:

### Removed Options
1. **`email.use_ssl`** - Previously controlled SMTP SSL/TLS connection
2. **`email.link_base`** - Previously specified the base URL for magic-link emails
3. **`telegram.bot_token`** - Previously configured Telegram bot token
4. **`telegram.chat_id`** - Previously configured Telegram chat ID

## How to Configure These Options

### Email Configuration

**Option 1: Use SSL (Port 465)**
```toml
[email]
smtp_host = "smtp.gmail.com"
smtp_port = 465
smtp_user = "your-email@gmail.com"
smtp_password = "your-app-password"
from_addr = "your-email@gmail.com"
```

**Option 2: Use TLS (Port 587) - Recommended**
```toml
[email]
smtp_host = "smtp.gmail.com"
smtp_port = 587
smtp_user = "your-email@gmail.com"
smtp_password = "your-app-password"
from_addr = "your-email@gmail.com"
```

> **Note:** The `use_ssl` option is no longer supported. Choose port 465 for SSL or port 587 for TLS.

### Telegram Configuration

Telegram configuration is now done via **environment variables** instead of the config file.

#### Set Environment Variables
```bash
# For bash
export STREAMLIT_TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
export STREAMLIT_TELEGRAM_CHAT_ID="YOUR_CHAT_ID"

# For zsh
export STREAMLIT_TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
export STREAMLIT_TELEGRAM_CHAT_ID="YOUR_CHAT_ID"

# For Windows PowerShell
$env:STREAMLIT_TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
$env:STREAMLIT_TELEGRAM_CHAT_ID="YOUR_CHAT_ID"

# For Windows CMD
set STREAMLIT_TELEGRAM_BOT_TOKEN=YOUR_BOT_TOKEN
set STREAMLIT_TELEGRAM_CHAT_ID=YOUR_CHAT_ID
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

Streamlit regularly updates its API to improve security and flexibility. These configuration options were deprecated in favor of:

1. **Environment Variables**: More secure, doesn't require file changes
2. **Secrets Management**: Better integration with secrets management systems
3. **Port Configuration**: SSL/TLS is now controlled via port numbers instead of separate flags

## Need Help?

- [Streamlit Telegram Integration Docs](https://docs.streamlit.io/library/advanced-features/telegram-integration)
- [Streamlit Email Config Docs](https://docs.streamlit.io/library/advanced-features/email)
- [Streamlit Secrets Management](https://docs.streamlit.io/library/advanced-features/secret-management)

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

# Email configuration (TLS recommended)
[email]
smtp_host = "smtp.gmail.com"
smtp_port = 587
smtp_user = "your-email@gmail.com"
smtp_password = "your-16-char-app-password"
from_addr = "your-email@gmail.com"

# Server settings
[server]
enableStaticServing = true
```

## Migration Checklist

- [ ] Remove `email.use_ssl` from config
- [ ] Remove `email.link_base` from config
- [ ] Remove `telegram.bot_token` from config
- [ ] Remove `telegram.chat_id` from config
- [ ] Add environment variables or secrets for Telegram
- [ ] Choose port 465 (SSL) or 587 (TLS) for email
- [ ] Update `config.toml` with new values
- [ ] Restart Streamlit to apply changes
