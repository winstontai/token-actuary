"""Loads secrets from `.env`.

Looks in the current repo root first, then in the MAIN checkout (so git worktrees
created for parallel sessions find the key without copying it).
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent


def _main_checkout_root() -> Path | None:
    try:
        common = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=REPO_ROOT, capture_output=True, text=True, check=True,
        ).stdout.strip()
        return Path(common).parent
    except Exception:
        return None


for candidate in [os.environ.get("ACTUARY_ENV_FILE"), REPO_ROOT / ".env",
                  (_main_checkout_root() or REPO_ROOT) / ".env"]:
    if candidate and Path(candidate).is_file():
        load_dotenv(candidate, override=False)


def require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is not set. Add it to .env in the project root.")
    return value


COINGECKO_API_KEY = os.environ.get("COINGECKO_API_KEY", "").strip()
# Caches, usage counters and subscriptions (gitignored). On a server, point this at a disk that survives restarts.
DATA_DIR = Path(os.environ.get("ACTUARY_DATA_DIR", "").strip() or REPO_ROOT / "data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
