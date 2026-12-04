#!/usr/bin/env python3
"""Migration script to update Streamlit config.toml for the new API.

Usage:
    python3 migrate_config.py

This script:
1. Checks if your config.toml has deprecated options
2. Removes deprecated email and telegram options
3. Saves a backup
4. Updates config.toml with the new structure
"""

import shutil
from pathlib import Path
import sys


def migrate_config():
    """Migrate Streamlit config.toml to remove deprecated options."""
    config_path = Path.home() / ".streamlit" / "config.toml"
    backup_path = config_path.with_suffix('.toml.backup')

    # Check if config.toml exists
    if not config_path.exists():
        print("✓ No config.toml found at the expected location.")
        print("  Your configuration will use default values from scripts/config.py")
        return True

    print(f"Found config.toml at: {config_path}")

    # Create backup
    backup_path.unlink(missing_ok=True)
    shutil.copy2(config_path, backup_path)
    print(f"✓ Created backup at: {backup_path}")

    # Read current config
    try:
        import tomllib
        with open(config_path, "rb") as f:
            config = tomllib.load(f)
    except Exception as e:
        print(f"✗ Error reading config.toml: {e}")
        print("  Please manually remove deprecated options:")
        print("    - Remove entire [email] section")
        print("    - Remove telegram.bot_token and telegram.chat_id")
        return False

    # Check for deprecated options
    deprecated_found = False

    # Remove [email] section
    if 'email' in config:
        print("✓ Found [email] section - removing (deprecated)")
        del config['email']
        deprecated_found = True

    # Remove telegram options
    if 'telegram' in config:
        telegram = config['telegram']
        if 'bot_token' in telegram:
            print("✓ Found telegram.bot_token - removing (deprecated)")
            del telegram['bot_token']
            deprecated_found = True
        if 'chat_id' in telegram:
            print("✓ Found telegram.chat_id - removing (deprecated)")
            del telegram['chat_id']
        if not telegram:  # Empty telegram section
            print("✓ Found empty [telegram] section - removing")
            del config['telegram']
            deprecated_found = True

    if not deprecated_found:
        print("✓ No deprecated options found - config is already updated!")
        print("  You may still want to configure Telegram and email via environment variables.")
        return True

    # Write updated config
    try:
        with open(config_path, "wb") as f:
            tomllib.dump(config, f)
        print(f"\n✓ Successfully updated config.toml")
        print("\nNext steps:")
        print("  1. Restart Streamlit: streamlit run app.py")
        print("  2. Configure Telegram (optional):")
        print("     export GEX_TELEGRAM_BOT_TOKEN='YOUR_BOT_TOKEN'")
        print("     export GEX_TELEGRAM_CHAT_ID='YOUR_CHAT_ID'")
        print("  3. Configure Email (optional):")
        print("     export GEX_SMTP_USER='your-email@gmail.com'")
        print("     export GEX_SMTP_PASSWORD='your-app-password'")
        return True
    except Exception as e:
        print(f"✗ Error writing config.toml: {e}")
        print(f"  Restoring backup from: {backup_path}")
        shutil.move(backup_path, config_path)
        return False


if __name__ == "__main__":
    success = migrate_config()
    sys.exit(0 if success else 1)
