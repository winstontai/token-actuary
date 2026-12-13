"""Thin CoinGecko wrappers for the dd part, all through `actuary.cg.get`.

Big reference lists (coins list with platforms, onchain networks, categories) are
cached under data/dd_cache/ so a memo costs ~8 live calls, not 12.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from .. import cg
from ..config import DATA_DIR
from ..limits import TTLCache

CACHE_DIR = DATA_DIR / "dd_cache"
DAY = 24 * 3600
LIVE_TTL = 120                     # many people ask about the same token at once
_live = TTLCache(400)
_lists: dict[Path, tuple[float, Any]] = {}      # parsed reference lists, reading 5 MB per question is slow
_list_lock = threading.RLock()
_failures = threading.local()


def start_counting_failures() -> None:
    _failures.paths = []


def failures() -> list[str]:
    """Requests that got no answer (not "unknown token") since start_counting_failures() in this thread."""
    if not hasattr(_failures, "paths"):
        _failures.paths = []
    return _failures.paths


def _cached(name: str, ttl: float, fetch) -> Any:
    path: Path = CACHE_DIR / f"{name}.json"
    with _list_lock:                                # one person fetches, the others wait for it
        if path.is_file() and time.time() - (at := path.stat().st_mtime) < ttl:
            if path in _lists and _lists[path][0] == at:
                return _lists[path][1]
            try:
                _lists[path] = (at, json.loads(path.read_text(encoding="utf-8")))
                return _lists[path][1]
            except ValueError:
                pass
        data = fetch()
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        _lists[path] = (path.stat().st_mtime, data)
        return data


def safe_get(path: str, params: dict | None = None) -> Any | None:
    """cg.get that returns None on 404/errors: one missing endpoint must not kill a memo.
    Errors other than "unknown token" are counted, so the memo can say it is incomplete."""
    key = (path, json.dumps(params or {}, sort_keys=True))
    if (hit := _live.get(key, LIVE_TTL)) is not None:
        return hit
    try:
        data = cg.get(path, params)
    except cg.QuotaExceeded:
        raise
    except Exception as e:
        if not (isinstance(e, cg.CoinGeckoError) and e.not_found):
            failures().append(path)
        return None
    _live.put(key, data)
    return data


# ---- cached reference data ----

def coins_list() -> list[dict]:
    return _cached("coins_list", DAY, lambda: cg.get("/coins/list", {"include_platform": "true"}))


def networks() -> dict[str, str | None]:
    """GeckoTerminal network id -> CoinGecko asset platform id."""
    def fetch():
        out: dict[str, str | None] = {}
        page = 1
        while page <= 10:
            d = cg.get("/onchain/networks", {"page": page})
            for n in d.get("data", []):
                out[n["id"]] = n["attributes"].get("coingecko_asset_platform_id")
            if not (d.get("links") or {}).get("next"):
                break
            page += 1
        return out
    return _cached("networks", 7 * DAY, fetch)


def categories_list() -> list[dict]:
    return _cached("categories_list", DAY, lambda: cg.get("/coins/categories/list"))


def categories_stats() -> list[dict]:
    return _cached("categories_stats", 6 * 3600, lambda: cg.get("/coins/categories"))


def platform_for_network(network: str) -> str | None:
    return networks().get(network)


def network_for_platform(platform: str) -> str | None:
    for net, plat in networks().items():
        if plat == platform:
            return net
    return None


# ---- live calls ----

def search(query: str) -> dict:
    return safe_get("/search", {"query": query}) or {}


def coin(coin_id: str) -> dict | None:
    return safe_get(f"/coins/{coin_id}", {
        "localization": "false", "tickers": "false", "market_data": "true",
        "community_data": "false", "developer_data": "false", "sparkline": "false"})


def markets(ids: list[str] | None = None, category: str | None = None, per_page: int = 250) -> list[dict]:
    params: dict[str, Any] = {"vs_currency": "usd", "order": "market_cap_desc", "per_page": per_page,
                              "page": 1, "price_change_percentage": "7d"}
    if ids:
        params["ids"] = ",".join(ids)
    if category:
        params["category"] = category
    return safe_get("/coins/markets", params) or []


def first_price_ts(coin_id: str) -> float | None:
    """Unix seconds of the first CoinGecko price point for a coin."""
    d = safe_get(f"/coins/{coin_id}/market_chart", {"vs_currency": "usd", "days": "max", "interval": "daily"})
    prices = (d or {}).get("prices") or []
    return prices[0][0] / 1000 if prices else None


def onchain_token(network: str, address: str) -> dict | None:
    return safe_get(f"/onchain/networks/{network}/tokens/{address}")


def token_info(network: str, address: str) -> dict | None:
    return safe_get(f"/onchain/networks/{network}/tokens/{address}/info")


def token_pools(network: str, address: str) -> list[dict]:
    d = safe_get(f"/onchain/networks/{network}/tokens/{address}/pools", {"page": 1})
    return (d or {}).get("data") or []


def top_holders(network: str, address: str) -> list[dict] | None:
    d = safe_get(f"/onchain/networks/{network}/tokens/{address}/top_holders")
    return (((d or {}).get("data") or {}).get("attributes") or {}).get("holders")


def search_pools(query: str, network: str | None = None) -> list[dict]:
    params = {"query": query}
    if network:
        params["network"] = network
    d = safe_get("/onchain/search/pools", params)
    return (d or {}).get("data") or []


def pool_ohlcv_day(network: str, pool: str, limit: int = 8) -> list[list[float]]:
    d = safe_get(f"/onchain/networks/{network}/pools/{pool}/ohlcv/day", {"limit": limit})
    return ((((d or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list")) or []


def similar_age_pools(network: str, age_hours: float) -> list[dict]:
    lo = max(0, int(age_hours * 0.5))
    hi = max(lo + 1, int(age_hours * 1.5) + 1)
    d = safe_get("/onchain/pools/megafilter", {
        "networks": network, "pool_created_hour_min": lo, "pool_created_hour_max": hi,
        "reserve_in_usd_min": 1000, "sort": "h24_tx_count_desc", "page": 1})
    return (d or {}).get("data") or []
