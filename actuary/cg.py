"""Shared CoinGecko Pro API client. Owned by the main session: do not edit from a
part's session. Add endpoint wrappers inside your own package using `get()`.

Key limits (checked 2026-12-13): 500 requests/min and 500k/month, SHARED by every
process using this key. Default throttle here is 6 req/s per process, and 15,000 requests a
day for all of them together (500k / 31 days, with some left over). The last fifth of the day's
allowance is kept for background work (wallet alerts), so curious strangers can't silence them.
"""
from __future__ import annotations

import contextvars
import os
import threading
import time
from contextlib import contextmanager
from typing import Any

import requests

from .config import DATA_DIR, require
from .limits import DailyMeter

BASE = "https://pro-api.coingecko.com/api/v3"
_session = requests.Session()
_session.mount("https://", requests.adapters.HTTPAdapter(pool_maxsize=40))
_lock = threading.Lock()
_next_slot = 0.0
MIN_INTERVAL = 1.0 / float(os.environ.get("CG_MAX_RPS", "6"))
DAILY_LIMIT = int(os.environ.get("CG_DAILY_LIMIT", "15000"))
QUESTIONS_SHARE = 0.8
METER = DailyMeter(DATA_DIR / "usage" / "coingecko.json")
_background: contextvars.ContextVar[bool] = contextvars.ContextVar("cg_background", default=False)


@contextmanager
def background():
    """Requests made inside may use the part of the daily allowance kept for wallet alerts."""
    token = _background.set(True)
    try:
        yield
    finally:
        _background.reset(token)


class CoinGeckoError(RuntimeError):
    """status is the HTTP code, or 0 when CoinGecko did not answer at all."""

    def __init__(self, status: int, path: str, body: str):
        super().__init__(f"CoinGecko {status} on {path}: {body[:200]}")
        self.status = status

    @property
    def not_found(self) -> bool:
        """CoinGecko answered that it does not know this token/pool (as opposed to an outage)."""
        return self.status in (400, 404, 422)


class DataUnavailable(RuntimeError):
    """CoinGecko could not be reached, so nothing can be said right now. Never turn this into odds."""


class QuotaExceeded(DataUnavailable):
    """Today's request allowance is used up."""


def _take_slot() -> None:
    """Wait for this request's turn. The lock is not held while waiting, so many threads queue fairly."""
    global _next_slot
    if METER.today() >= DAILY_LIMIT * (1.0 if _background.get() else QUESTIONS_SHARE):
        raise QuotaExceeded("today's CoinGecko allowance is used up")
    with _lock:
        now = time.monotonic()
        start = max(now, _next_slot)
        _next_slot = start + MIN_INTERVAL
    if start > now:
        time.sleep(start - now)
    METER.add(1)


def get(path: str, params: dict[str, Any] | None = None, retries: int = 4) -> Any:
    """GET a Pro API path such as "/coins/list" or "/onchain/networks/solana/new_pools"."""
    headers = {"accept": "application/json", "x-cg-pro-api-key": require("COINGECKO_API_KEY")}
    for attempt in range(retries + 1):
        _take_slot()
        try:
            r = _session.get(BASE + path, params=params, headers=headers, timeout=30)
        except requests.RequestException as e:          # timeout or dropped connection
            if attempt < min(retries, 2):
                time.sleep(2 ** attempt)
                continue
            raise CoinGeckoError(0, path, f"no answer ({type(e).__name__})") from None
        if r.status_code == 200:
            return r.json()
        if r.status_code in (429, 500, 502, 503, 504) and attempt < retries:
            time.sleep(min(30, 2 ** attempt * (int(r.headers.get("retry-after", 0)) or 1)))
            continue
        raise CoinGeckoError(r.status_code, path, r.text)


# ---- public URLs for Source links (clickable by judges, never contain the key) ----

def coin_page(coingecko_id: str) -> str:
    return f"https://www.coingecko.com/en/coins/{coingecko_id}"


def pool_page(network: str, pool_address: str) -> str:
    return f"https://www.geckoterminal.com/{network}/pools/{pool_address}"


def token_page(network: str, token_address: str) -> str:
    return f"https://www.geckoterminal.com/{network}/tokens/{token_address}"


def api_ref(path: str) -> str:
    """Fallback Source url for data that has no public page."""
    return f"coingecko-api:{path}"
