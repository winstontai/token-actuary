"""Turn a ticker, CoinGecko id, or contract/mint address into a TokenRef."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .. import cg
from ..contracts import TokenRef
from ..survival import COIN_OF
from . import api
from .fmt import num

BASE58 = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
EVM = re.compile(r"^0x[0-9a-fA-F]{40}$")
DEFAULT_NETWORK = "solana"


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


def _from_address(address: str, network: str | None) -> Resolution:
    net = network
    if net is None:
        if BASE58.match(address):
            net = DEFAULT_NETWORK
        else:
            for p in api.search_pools(address):
                rel = p.get("relationships") or {}
                ids = [((rel.get(k) or {}).get("data") or {}).get("id", "") for k in ("base_token", "quote_token")]
                hit = next((i for i in ids if i.lower().endswith("_" + address.lower())), None)
                if hit:
                    net = hit.rsplit("_", 1)[0]
                    break
            net = net or "eth"
    coin = _coin_by_address(address)
    attrs = ((api.onchain_token(net, address) or {}).get("data") or {}).get("attributes") or {}
    if not attrs and not coin:
        raise TokenNotFound(f"No token at {address} on {net}.")
    return Resolution(TokenRef(
        network=net, address=attrs.get("address") or address,
        symbol=(attrs.get("symbol") or (coin or {}).get("symbol") or "").upper() or None,
        name=attrs.get("name") or (coin or {}).get("name"),
        coingecko_id=COIN_OF.get(address) or (coin or {}).get("id") or attrs.get("coingecko_coin_id")))


def _from_listed(query: str, network: str | None) -> Resolution | None:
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
        else:  # fuzzy name match ("dogwif"), only if the hit really contains the query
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

    picked = _pick_platform(best, network)
    if picked:
        net, addr = picked
    else:  # native coin (bitcoin) or a chain GeckoTerminal does not index
        net, addr = (network or best.get("id")), best["id"]
    return Resolution(
        TokenRef(network=net, address=addr, symbol=(best.get("symbol") or "").upper() or None,
                 name=best.get("name"), coingecko_id=best["id"]),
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
    address = best_id.split("_", 1)[1]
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
    q = query.strip().lstrip("$")
    if not q:
        raise TokenNotFound("Empty query.")
    if is_address(q):
        return _from_address(q, network)
    res = _from_listed(q, network) or _from_pools(q, network)
    if res is None:
        raise TokenNotFound(f"No token matches \"{query}\"" + (f" on {network}." if network else "."))
    return res
