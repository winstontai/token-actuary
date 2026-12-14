"""Read the token out of a link people paste (CoinGecko, GeckoTerminal, DEX Screener, pump.fun, ...).

The link itself is never opened: only the coin name or address written in it is used.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

_URL = re.compile(r"(?:https?://\S+|(?<![\w@./])(?:[\w-]+\.)+[a-z]{2,}/\S+)", re.I)
_ADDRESS = re.compile(r"(?<![0-9A-Za-z])(?:0x[0-9a-fA-F]{64}|0x[0-9a-fA-F]{40}|(?!0x)[0-9A-Za-z]{32,44})(?![0-9A-Za-z])")
_SEGMENT = re.compile(r"[\w:-]{26,140}")               # Sui and TON addresses have more than letters and digits
_SLUG = re.compile(r"[\w.-]{1,100}")

# what people call a network -> GeckoTerminal's id
ALIASES = {"sol": "solana", "ethereum": "eth", "mainnet": "eth", "bnb": "bsc", "bnb-chain": "bsc", "binance": "bsc",
           "polygon": "polygon_pos", "matic": "polygon_pos", "avalanche": "avax", "arb": "arbitrum", "op": "optimism",
           "sui": "sui-network"}
_HOST_NETWORK = {"solscan.io": "solana", "pump.fun": "solana", "jup.ag": "solana", "raydium.io": "solana",
                 "solana.fm": "solana", "etherscan.io": "eth", "basescan.org": "base", "bscscan.com": "bsc"}
# the side of a pair nobody is asking about
_MONEY = {"so11111111111111111111111111111111111111112", "epjfwdd5aufqssqem2qn1xzybapc8g4weggkzwytdt1v",
          "es9vmfrzacermjfrf4h2fyd4kconky11mcce8benwnyb"}


@dataclass
class Link:
    kind: str                    # "coin" = CoinGecko page name, "pool" = probably a pool, "address" = token or wallet
    value: str
    network: str | None = None


def find_url(text: str) -> str | None:
    m = _URL.search(text or "")
    return m.group(0).rstrip(").,;!?>]\"'") if m else None


def read_link(url: str) -> Link | None:
    """What the link points at, or None when there is no coin or address in it."""
    try:
        u = urlsplit(url if "://" in url else "https://" + url)
        host = (u.hostname or "").removeprefix("www.")
    except ValueError:
        return None
    parts = [unquote(p) for p in u.path.split("/") if p]

    def on(site: str) -> bool:
        return host == site or host.endswith("." + site)

    if on("coingecko.com"):
        if "coins" in parts[:-1] and _SLUG.fullmatch(slug := parts[parts.index("coins") + 1].lower()):
            return Link("coin", slug)
        return None
    if on("geckoterminal.com"):
        for i, p in enumerate(parts[1:-1], 1):
            if p in ("pools", "tokens") and _SEGMENT.fullmatch(parts[i + 1]):
                return Link("pool" if p == "pools" else "address", parts[i + 1], parts[i - 1].lower())
        return None
    if on("dexscreener.com"):                           # writes Solana addresses in lower case
        if len(parts) >= 2 and _SEGMENT.fullmatch(parts[1]):
            return Link("pool", parts[1], parts[0].lower())
        return None
    network = next((n for h, n in _HOST_NETWORK.items() if on(h)), None)
    if on("birdeye.so") and (m := re.search(r"(?:^|&)chain=([\w-]+)", u.query)):
        network = m.group(1).lower()
    found = _ADDRESS.findall("/".join(parts)) or _ADDRESS.findall(unquote(u.query))
    found = [a for a in found if a.lower() not in _MONEY] or found
    return Link("address", found[-1], network) if found else None
