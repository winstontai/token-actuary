"""Turn a ticker, name, CoinGecko id, contract/mint or pool address, or a pasted link into a TokenRef."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .. import cg
from ..contracts import TokenRef
from ..survival import COIN_OF
from . import api
from .fmt import num
from .links import ALIASES, find_url, read_link

BASE58 = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
EVM = re.compile(r"^0x[0-9a-fA-F]{40}$")
DEFAULT_NETWORK = "solana"
# In a pool these are what people pay with, the other token is the one they mean.
_PAY_WITH = {"solana", "wrapped-solana", "usd-coin", "tether", "weth", "ethereum", "wbnb", "binancecoin", "dai"}


class TokenNotFound(LookupError):
    pass


@dataclass
class Resolution:
    token: TokenRef
    alternatives: list[str] = field(default_factory=list)   # "BONK on Ethereum (bonk-eth, vol $1.2M)"
    note: str | None = None


def is_address(q: str) -> bool:
    return bool(BASE58.match(q) or EVM.match(q))


def _same_addr(a: str, b: str) -> bool:
    return a.lower() == b.lower() if a.startswith("0x") else a == b


def _coin_by_address(address: str) -> dict | None:
    for c in api.coins_list():
        for addr in (c.get("platforms") or {}).values():
            if addr and _same_addr(addr, address):
                return c
    return None


def _pick_platform(coin: dict, network: str | None) -> tuple[str, str] | None:
    """(gt_network, address) for the requested network, else Solana, else the coin's first platform."""
    platforms = {k: v for k, v in (coin.get("platforms") or {}).items() if k and v}
    if network:
        plat = api.platform_for_network(network) or network
        return (network, platforms[plat]) if plat in platforms else None
    if "solana" in platforms:
        return DEFAULT_NETWORK, platforms["solana"]
    for plat, addr in platforms.items():
        net = api.network_for_platform(plat)
        if net:
            return net, addr
    return None


def _search_address(address: str, network: str | None) -> tuple[str, str] | None:
    """(network, token address) for a token or pool address in any upper/lower case, or None."""
    end = "_" + address.lower()
    for p in api.search_pools(address, network):
        rel = p.get("relationships") or {}
        base, quote = (((rel.get(k) or {}).get("data") or {}).get("id", "") for k in ("base_token", "quote_token"))
        for token_id in (base, quote):
            if token_id.lower().endswith(end):
                return token_id[:-len(end)], token_id[1 - len(end):]
        if (p.get("id") or "").lower().endswith(end):
            net = p["id"][:-len(end)]
            base, quote = (i.removeprefix(net + "_") for i in (base, quote))
            return net, quote if quote and (_coin_by_address(base) or {}).get("id") in _PAY_WITH else base
    return None


def _from_address(address: str, network: str | None, pool_first: bool = False) -> Resolution:
    """A token address, or a pool address (then the token traded in it)."""
    evm_anywhere = network is None and not BASE58.match(address)
    if (pool_first or evm_anywhere) and (hit := _search_address(address, network)):
        return _from_token_address(hit[1], hit[0])
    try:
        return _from_token_address(address, network or (DEFAULT_NETWORK if BASE58.match(address) else "eth"))
    except TokenNotFound:
        if pool_first or evm_anywhere or not (hit := _search_address(address, network)):
            raise
    return _from_token_address(hit[1], hit[0])


def _from_token_address(address: str, net: str) -> Resolution:
    coin = _coin_by_address(address)
    attrs = ((api.onchain_token(net, address) or {}).get("data") or {}).get("attributes") or {}
    if not attrs and not coin:
        raise TokenNotFound(f"No token at {address} on {net}.")
    return Resolution(TokenRef(
        network=net, address=attrs.get("address") or address,
        symbol=(attrs.get("symbol") or (coin or {}).get("symbol") or "").lstrip("$").upper() or None,
        name=attrs.get("name") or (coin or {}).get("name"),
        coingecko_id=COIN_OF.get(address) or (coin or {}).get("id") or attrs.get("coingecko_coin_id")))


def _token_of(coin: dict, network: str | None) -> TokenRef:
    # no platform: a native coin (bitcoin) or a chain GeckoTerminal does not index
    net, addr = _pick_platform(coin, network) or ((network or coin["id"]), coin["id"])
    return TokenRef(network=net, address=addr, symbol=(coin.get("symbol") or "").upper() or None,
                    name=coin.get("name"), coingecko_id=coin["id"])


def _from_coin_page(slug: str) -> Resolution:
    """The coin behind coingecko.com/en/coins/<slug>. The slug is not always the id: "dogwifhat" is "dogwifcoin"."""
    coins = {c["id"]: c for c in api.coins_list()}

    def slug_of(coin_id: str) -> str | None:
        return (api.coin(coin_id) or {}).get("web_slug")
    if slug in coins and slug_of(slug) in (slug, None):
        return Resolution(_token_of(coins[slug], None))
    for c in api.search(slug.replace("-", " ")).get("coins", [])[:5]:
        if c["id"] in coins and slug_of(c["id"]) == slug:
            return Resolution(_token_of(coins[c["id"]], None))
    if slug in coins:
        return Resolution(_token_of(coins[slug], None))
    raise TokenNotFound("CoinGecko has no coin at that link.")


def _from_link(url: str) -> Resolution:
    link = read_link(url)
    if link is None:
        raise TokenNotFound("I can't find a token in that link. I can read links from CoinGecko, GeckoTerminal, "
                            "DEX Screener, pump.fun, Birdeye, Solscan and Jupiter, or paste the contract address.")
    if link.kind == "coin":
        return _from_coin_page(link.value)
    try:
        return _from_address(link.value, known_network(link.network), pool_first=link.kind == "pool")
    except TokenNotFound:
        raise TokenNotFound("CoinGecko doesn't know the token in that link.") from None


def known_network(name: str | None) -> str | None:
    """GeckoTerminal's id for a network name ("ethereum" -> "eth"), None when it has no such network."""
    n = ALIASES.get((name or "").lower(), (name or "").lower())
    return n if n and n in api.networks() else None


def _split_network(q: str) -> tuple[str, str | None]:
    """"WIF solana" / "PEPE on base" -> the token and the network. A coin's full name wins ("Wrapped Solana")."""
    words = q.split()
    if len(words) < 2 or not (net := known_network(words[-1])):
        return q, None
    if any((c.get("name") or "").lower() == q.lower() for c in api.coins_list()):
        return q, None
    words.pop()
    if len(words) > 1 and words[-1].lower() == "on":
        words.pop()
    return " ".join(words), net


def _from_listed(query: str, network: str | None, guess: bool = True) -> Resolution | None:
    """`guess`: also accept a coin whose name only contains the query ("dogwif")."""
    q = query.lower()
    coins = api.coins_list()
    exact_id = [c for c in coins if c["id"] == q]
    by_symbol = [c for c in coins if (c.get("symbol") or "").lower() == q]
    by_name = [c for c in coins if (c.get("name") or "").lower() == q]
    if exact_id and "-" in q:          # "dogwifcoin"-style ids are unambiguous
        candidates = exact_id
    else:                              # "wif" may be both a dead coin's id and a live ticker
        candidates = exact_id + [c for c in by_symbol if c not in exact_id] or by_name
    if not candidates or len(candidates) > 50:
        # Let CoinGecko's own search order them (it ranks by market cap) before the 50-id markets call.
        found = api.search(query).get("coins", [])[:25]
        if candidates:
            rank = {c["id"]: i for i, c in enumerate(found)}
            candidates.sort(key=lambda c: rank.get(c["id"], len(rank)))
        elif guess:  # fuzzy name match ("dogwif"), only if the hit really contains the query
            top = [c["id"] for c in found[:1]
                   if q in (c.get("name") or "").lower() or q in (c.get("symbol") or "").lower()]
            candidates = [c for c in coins if c["id"] in top]
    if network:
        candidates = [c for c in candidates if _pick_platform(c, network)]
    if not candidates:
        return None

    # Most liquid first: 24h volume, then market cap.
    mk = {m["id"]: m for m in api.markets(ids=[c["id"] for c in candidates[:50]])} if len(candidates) > 1 else {}
    def liq(c):
        m = mk.get(c["id"], {})
        return (num(m.get("total_volume")) or 0, num(m.get("market_cap")) or 0)
    candidates.sort(key=liq, reverse=True)
    best = candidates[0]

    alts = []
    for c in candidates[1:4]:
        vol = num(mk.get(c["id"], {}).get("total_volume"))
        alts.append(f"{c['name']} ({c['id']}" + (f", 24h vol ${vol:,.0f})" if vol else ")"))
    more = len(candidates) - 1 - len(alts)
    if more > 0:
        alts.append(f"+{more} more")

    return Resolution(
        _token_of(best, network),
        alternatives=alts,
        note=(f"{len(candidates)} CoinGecko coins match \"{query}\"; picked the most liquid."
              if len(candidates) > 1 else None))


def _from_pools(query: str, network: str | None) -> Resolution | None:
    net = network or DEFAULT_NETWORK
    q = query.lower()
    groups: dict[str, dict] = {}
    for p in api.search_pools(query, net):
        a = p.get("attributes") or {}
        base_id = (((p.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id", "")
        sym = (a.get("name") or "").split(" / ")[0].strip()
        if sym.lower() != q:
            continue
        g = groups.setdefault(base_id, {"symbol": sym, "liq": 0.0})
        g["liq"] += min(num(a.get("reserve_in_usd")) or 0, 1e9)
    if not groups:
        return None
    ranked = sorted(groups.items(), key=lambda kv: kv[1]["liq"], reverse=True)
    best_id, best = ranked[0]
    address = best_id.removeprefix(net + "_")
    attrs = ((api.onchain_token(net, address) or {}).get("data") or {}).get("attributes") or {}
    alts = [f"{g['symbol']} at {i.split('_', 1)[1]} (liquidity ${g['liq']:,.0f})" for i, g in ranked[1:4]]
    return Resolution(
        TokenRef(network=net, address=address, symbol=(attrs.get("symbol") or best["symbol"]).upper(),
                 name=attrs.get("name") or best["symbol"], coingecko_id=attrs.get("coingecko_coin_id")),
        alternatives=alts,
        note=(f"{len(ranked)} unlisted tokens use the ticker {best['symbol']}; picked the most liquid."
              if len(ranked) > 1 else None))


def resolve(query: str, network: str | None = None) -> Resolution:
    """Raises TokenNotFound only when CoinGecko really answered "no such token"."""
    api.start_counting_failures()
    try:
        return _resolve(query, network)
    except TokenNotFound:
        if api.failures():
            raise cg.DataUnavailable("CoinGecko isn't answering right now.") from None
        raise


def _resolve(query: str, network: str | None) -> Resolution:
    if url := find_url(query):
        return _from_link(url)
    q = " ".join(query.split()).lstrip("$")
    if not q:
        raise TokenNotFound("Empty query.")
    guess = True
    if network:
        network = known_network(network) or network
    else:
        whole = q
        q, network = _split_network(q)
        guess = q == whole                             # "wrapped solana" must not become the first coin called "wrapped..."
    if is_address(q):
        return _from_address(q, network)
    res = _from_listed(q, network, guess) or _from_pools(q, network)
    if res is None:
        raise TokenNotFound(f"No token matches \"{query}\"" + (f" on {network}." if network else "."))
    return res
