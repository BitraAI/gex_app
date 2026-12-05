# Environment Variable Configuration Guide

## The Old (Incorrect) Way ❌
```bash
export SMTP_HOST="smtp.gmail.com"
export SMTP_PORT=587
export SMTP_USER="your-email@gmail.com"
export SMTP_PASSWORD="your-app-password"
export TELEGRAM_BOT_TOKEN="your_bot_token"
export TELEGRAM_CHAT_ID="your_chat_id"
```

**This does NOT work with this app!** The app expects a different naming convention.

## The New (Correct) Way ✅

### Email Configuration
Use the **GEX_** prefix for email settings:

```bash
# SMTP settings
export GEX_SMTP_HOST="smtp.gmail.com"
export GEX_SMTP_PORT="587"          # Use 587 for TLS or 465 for SSL
export GEX_SMTP_USER="your-email@gmail.com"
export GEX_SMTP_PASSWORD="your-16-char-app-password"
export GEX_SMTP_FROM="your-email@gmail.com"  # Optional, defaults to SMTP_USER
export GEX_LINK_BASE="http://localhost:8501" # Optional, default for email links

# Example for Gmail
export GEX_SMTP_HOST="smtp.gmail.com"
export GEX_SMTP_PORT="587"
export GEX_SMTP_USER="your-email@gmail.com"
export GEX_SMTP_PASSWORD="abcd efgh ijkl mnop"  # 16-character app password
export GEX_SMTP_FROM="your-email@gmail.com"
export GEX_LINK_BASE="http://localhost:8501"
```

### Telegram Configuration
Use the **GEX_TELEGRAM_** prefix for Telegram settings:

```bash
export GEX_TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"     # From @BotFather
export GEX_TELEGRAM_CHAT_ID="YOUR_CHAT_ID"         # Private message /getUpdates
```

### How to Get These Values

#### Gmail SMTP Credentials
1. Enable 2-Factor Authentication on your Google account
2. Generate an App Password: https://myaccount.google.com/apppasswords
3. Use the 16-character app password (no spaces)

#### Telegram Bot Token
1. Create a bot via @BotFather on Telegram
2. Get your bot token: `/newbot` -> follow instructions
3. Token format: `123456789:ABCdefGHIjklMNOpqrsTUVwxyz`

#### Telegram Chat ID
1. Open a direct message with your bot on Telegram
2. Send `/start` to the bot
3. Use `@userinfobot` or `@get_id_bot` to get your chat ID
4. Or inspect the network requests when sending a test message

## Setting Up Environment Variables

### Option 1: Interactive Setup Script
```bash
cd ./
./.streamlit/setup_env.sh
```
This will guide you through the configuration process and save settings to `~/.streamlit/env.local`

### Option 2: Manual Setup
Add to your shell configuration file (`~/.bashrc`, `~/.zshrc`, etc.):

```bash
# Email configuration (optional)
export GEX_SMTP_HOST="smtp.gmail.com"
export GEX_SMTP_PORT="587"
export GEX_SMTP_USER="your-email@gmail.com"
export GEX_SMTP_PASSWORD="your-app-password"
export GEX_SMTP_FROM="your-email@gmail.com"
export GEX_LINK_BASE="http://localhost:8501"

# Telegram configuration (optional)
export GEX_TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
export GEX_TELEGRAM_CHAT_ID="YOUR_CHAT_ID"
```

Then source the file or restart your terminal:
```bash
source ~/.bashrc  # or ~/.zshrc
```

### Option 3: Per-Session Setup
```bash
# Set variables before running Streamlit
export GEX_SMTP_HOST="smtp.gmail.com"
export GEX_SMTP_PORT="587"
export GEX_SMTP_USER="your-email@gmail.com"
export GEX_SMTP_PASSWORD="your-app-password"

export GEX_TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
export GEX_TELEGRAM_CHAT_ID="YOUR_CHAT_ID"

# Now run Streamlit
streamlit run app.py
```

## Loading Settings from File

After running `./.streamlit/setup_env.sh`, you can load the saved settings:

```bash
source ~/.streamlit/env.local
streamlit run app.py
```

Or add to your shell profile so it loads automatically:
```bash
echo "source ~/.streamlit/env.local" >> ~/.bashrc
echo "source ~/.streamlit/env.local" >> ~/.zshrc
```

## Verification

Check if your environment variables are set:

```bash
# Check email
echo "SMTP_HOST: $GEX_SMTP_HOST"
echo "SMTP_USER: $GEX_SMTP_USER"
echo "SMTP_PORT: $GEX_SMTP_PORT"

# Check Telegram
echo "TELEGRAM_BOT_TOKEN: $GEX_TELEGRAM_BOT_TOKEN"
echo "TELEGRAM_CHAT_ID: $GEX_TELEGRAM_CHAT_ID"
```

## What Happens Without These Variables?

- **Email**: Falls back to defaults from `scripts/config.py` (SMTP_HOST empty, disabled)
- **Telegram**: Falls back to empty strings (no alerts sent)

Both are optional! If you don't configure them, the app will work without them.

## Need Help?

- Run the setup script: `./.streamlit/setup_env.sh`
- Check `.streamlit/CONFIG_MIGRATION.md` for more details
- Check `.streamlit/CONFIG_TROUBLESHOOTING.md` for troubleshooting tips
