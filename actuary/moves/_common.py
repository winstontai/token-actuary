"""Helpers shared by `actuary.moves` and `actuary.watcher` (both owned by the moves session).

- `cget`: `cg.get` with a small in-process TTL cache, so a poll loop and several
  notes about the same token do not re-spend the shared 500 req/min budget.
- `disk_cached`: day-scale cache for big lists (coins list with platforms, networks).
- Number formatting and Telegram (legacy) Markdown escaping.
"""
from __future__ import annotations

import json
import math
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .. import cg
from ..config import DATA_DIR
from ..limits import TTLCache

MOVES_DIR = DATA_DIR / "moves"
MOVES_DIR.mkdir(parents=True, exist_ok=True)

_mem = TTLCache(1500)


def cget(path: str, params: dict | None = None, ttl: float = 60.0) -> Any:
    """Cached GET. `ttl` seconds; 0 disables the cache."""
    key = path + "?" + json.dumps(params or {}, sort_keys=True)
    if ttl and (hit := _mem.get(key, ttl)) is not None:
        return hit
    data = cg.get(path, params)
    if ttl:
        _mem.put(key, data)
    return data


def clear_cache() -> None:
    _mem.clear()


def disk_cached(name: str, ttl_s: float, fetch: Callable[[], Any], directory: Path | None = None) -> Any:
    path = (directory or MOVES_DIR) / name
    if path.is_file() and time.time() - path.stat().st_mtime < ttl_s:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            pass
    data = fetch()
    path.write_text(json.dumps(data), encoding="utf-8")
    return data


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------- parsing

def num(x: Any) -> float | None:
    """Parse CoinGecko's stringly numbers; None for missing / non-finite."""
    if x is None or x == "":
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def hours_since(dt: datetime | None, now: datetime | None = None) -> float | None:
    if dt is None:
        return None
    now = now or datetime.now(timezone.utc)
    return (now - dt).total_seconds() / 3600.0


# ---------------------------------------------------------------- formatting

def fmt_pct(x: float | None, signed: bool = True) -> str:
    if x is None:
        return "n/a"
    if abs(x) >= 1000:
        s = f"{x:+,.0f}%" if signed else f"{x:,.0f}%"
    else:
        s = f"{x:+.1f}%" if signed else f"{x:.1f}%"
    return s


def fmt_usd(x: float | None) -> str:
    if x is None:
        return "n/a"
    a = abs(x)
    if a >= 1e9:
        return f"${x / 1e9:.2f}B"
    if a >= 1e6:
        return f"${x / 1e6:.2f}M"
    if a >= 1e4:
        return f"${x / 1e3:.1f}k"
    if a >= 1:
        return f"${x:,.0f}"
    return fmt_price(x)


def fmt_price(x: float | None) -> str:
    if x is None:
        return "n/a"
    if x == 0:
        return "$0"
    if abs(x) >= 1:
        return f"${x:,.4g}" if abs(x) < 1000 else f"${x:,.0f}"
    # 4 significant digits for sub-dollar prices
    digits = max(2, 3 - int(math.floor(math.log10(abs(x)))))
    return f"${x:.{digits}f}"


def fmt_age(hours: float | None) -> str:
    if hours is None:
        return "n/a"
    if hours < 1:
        return f"{hours * 60:.0f} min"
    if hours < 48:
        return f"{hours:.0f}h"
    return f"{hours / 24:.0f} days"


def fmt_pct_prob(p: float) -> str:
    return f"{p * 100:.0f}%"


def short_addr(a: str) -> str:
    return a if len(a) <= 10 else f"{a[:4]}…{a[-4:]}"


_MD_SPECIAL = "_*`["


def md(s: Any) -> str:
    """Escape text for Telegram legacy Markdown (parse_mode="Markdown")."""
    out = str(s)
    for ch in _MD_SPECIAL:
        out = out.replace(ch, "\\" + ch)
    return out


def md_link(text: str, url: str) -> str:
    if not url.startswith("http"):
        return md(text)
    clean = text.replace("[", "(").replace("]", ")")
    return f"[{clean}]({url.replace(')', '%29')})"


# ---------------------------------------------------------------- public pages

def category_page(category_id: str) -> str:
    return f"https://www.coingecko.com/en/categories/{category_id}"


def gt_category_page(category_id: str) -> str:
    return f"https://www.geckoterminal.com/category/{category_id}"


def tx_page(network: str, tx_hash: str) -> str:
    if network == "solana":
        return f"https://solscan.io/tx/{tx_hash}"
    return f"https://www.geckoterminal.com/{network}"


# ---------------------------------------------------------------- network ids

def _fetch_networks() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for page in range(1, 11):
        d = cg.get("/onchain/networks", {"page": page})
        rows = d.get("data") or []
        for r in rows:
            plat = (r.get("attributes") or {}).get("coingecko_asset_platform_id")
            if plat:
                mapping[plat] = r["id"]
        if len(rows) < 100:
            break
    return mapping


_KNOWN_NETWORKS = {"solana": "solana", "ethereum": "eth", "binance-smart-chain": "bsc", "base": "base",
                   "arbitrum-one": "arbitrum", "polygon-pos": "polygon_pos", "avalanche": "avax"}


def gt_network(platform_id: str) -> str | None:
    """CoinGecko asset platform id -> GeckoTerminal network id."""
    if platform_id in _KNOWN_NETWORKS:
        return _KNOWN_NETWORKS[platform_id]
    try:
        return disk_cached("networks.json", 7 * 86400, _fetch_networks).get(platform_id)
    except Exception:
        return None
