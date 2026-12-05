# Configuration & Environment Setup Guide

The app is configured through **`.streamlit/config.toml`**, which
`scripts/config.py` parses once at import time. A small set of
**environment variables** can override individual values — useful for
secrets, service deployments, or per-shell experiments.

> Configuration is read **once** when the app starts. Restart Streamlit
> after changing `config.toml` or exporting variables.

## Files in this folder

| File | Purpose | Committed? |
|---|---|---|
| `config.toml` | Active configuration. Copy from `config.toml.example`. | No (gitignored — may hold secrets) |
| `config.toml.example` | Documented TOML template. | Yes |
| `env.local` | Optional shell exports. Only the variables listed below are honored. | No (gitignored) |
| `env.local.example` | Template for `env.local`. | Yes |
| `ENV_SETUP_GUIDE.md` | This document. | Yes |

## Configuration file

Create `.streamlit/config.toml` (or copy `config.toml.example`) with the
sections you need. Every value is optional except the Schwab credentials.

```toml
# Schwab OAuth — required for market data.
[schwab]
client_id = "YOUR_CLIENT_ID"
client_secret = "YOUR_CLIENT_SECRET"
callback_url = "https://127.0.0.1:8182/"
token_file = "~/.local/share/gex_app/schwab_token.json"
max_token_age_days = 7

# Telegram alerts — optional; disabled when either value is empty.
[telegram]
bot_token = "123456:ABC-YOUR-TOKEN"
chat_id = "-1001234567890"

# Email (magic-link login + approval delivery) — optional.
[email]
smtp_host = "smtp.gmail.com"
smtp_port = 587
smtp_user = "your-email@gmail.com"
smtp_password = "your-16-char-app-password"
from_addr = "your-email@gmail.com"
use_ssl = false
link_base = "http://localhost:8501"
operator_addr = "your-email@gmail.com"   # access requests; defaults to from_addr

# Streamlit server settings.
[server]
enableStaticServing = true
```

## Environment overrides

These variables take precedence over the matching `config.toml` values.
They work whether or not `config.toml` exists.

| Variable | Overrides |
|---|---|
| `SCHWAB_CLIENT_ID` | `[schwab] client_id` |
| `SCHWAB_CLIENT_SECRET` | `[schwab] client_secret` |
| `GEX_TELEGRAM_BOT_TOKEN` | `[telegram] bot_token` |
| `GEX_TELEGRAM_CHAT_ID` | `[telegram] chat_id` |
| `GEX_SMTP_USER` | `[email] smtp_user` |
| `GEX_SMTP_PASSWORD` | `[email] smtp_password` |

> **Note:** SMTP host/port/from address/link base are read **only** from
> `config.toml`. `GEX_SMTP_HOST`, `GEX_SMTP_PORT`, `GEX_SMTP_FROM`, and
> `GEX_LINK_BASE` are **not** read by the app.

### Using `env.local`

`env.local` is a plain shell file, not a TOML file. Load it before
starting the app:

```bash
source .streamlit/env.local
uv run streamlit run app.py
```

You can also source it from your shell profile so it loads automatically:

```bash
echo "source $(pwd)/.streamlit/env.local" >> ~/.bashrc
```

A minimal `env.local` (see `env.local.example`):

```bash
export SCHWAB_CLIENT_ID="YOUR_CLIENT_ID"
export SCHWAB_CLIENT_SECRET="YOUR_CLIENT_SECRET"
export GEX_TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
export GEX_TELEGRAM_CHAT_ID="YOUR_CHAT_ID"
export GEX_SMTP_USER="your-email@gmail.com"
export GEX_SMTP_PASSWORD="your-16-char-app-password"
```

## Getting the values

### Schwab API credentials

1. Create an app at <https://developer.schwab.com>.
2. Set the callback URL to `https://127.0.0.1:8182/`.
3. Copy the **App Key** (`client_id`) and **App Secret** (`client_secret`).

### Gmail SMTP

1. Enable 2-Factor Authentication on your Google account.
2. Generate an App Password: <https://myaccount.google.com/apppasswords>.
3. Use the 16-character app password with spaces removed. Gmail rejects
   your normal account password for SMTP.

### Telegram

1. Create a bot via **@BotFather** (`/newbot`) and copy the token.
   Format: `123456789:ABCdefGHIjklMNOpqrsTUVwxyz`.
2. Send `/start` to your bot, then use **@userinfobot** (or
   `/getUpdates`) to find the chat ID. Group IDs look like `-100xxxxxxxxxx`.
3. If using a group, add the bot to the group.

See `TELEGRAM.md` for details on alert triggers and testing.

## Verification

Check that `scripts/config.py` loaded what you expect:

```bash
python - <<'PY'
from scripts import config
print("Schwab client_id set:", bool(config.CLIENT_ID))
print("Schwab client_secret set:", bool(config.CLIENT_SECRET))
print("Telegram configured:", bool(config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID))
print("Email configured:", bool(config.SMTP_HOST))
print("Config errors:", config.validate_config())
PY
```

Or inspect the effective environment:

```bash
echo "SCHWAB_CLIENT_ID: $SCHWAB_CLIENT_ID"
echo "GEX_TELEGRAM_CHAT_ID: $GEX_TELEGRAM_CHAT_ID"
echo "GEX_SMTP_USER: $GEX_SMTP_USER"
```

## If nothing is configured

- **Schwab** — required; the app shows a setup page until credentials are
  present (`config.validate_config()` reports what is missing).
- **Telegram** — disabled silently; no alerts are sent.
- **Email** — disabled; magic-link and approval URLs are written to the
  app log instead of being emailed.

## Need Help?

- See the **Configuration** and **Setup** sections of `README.md`.
- Telegram setup details: `TELEGRAM.md`.
