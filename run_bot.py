"""Start the Token Actuary Telegram bot (long polling).

    python run_bot.py

Needs TELEGRAM_BOT_TOKEN in .env (from @BotFather). ANTHROPIC_API_KEY is optional:
without it the slash commands work and free-text questions are turned off.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from actuary import config  # noqa: E402,F401  (loads .env)

if __name__ == "__main__":
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("TELEGRAM_BOT_TOKEN is not set.\n"
              "Create a bot with @BotFather on Telegram, then add this line to .env in the project root:\n"
              "    TELEGRAM_BOT_TOKEN=123456:ABC...\n"
              "and run `python run_bot.py` again.", file=sys.stderr)
        sys.exit(2)
    from actuary.interfaces.telegram_bot import main
    main(token)
