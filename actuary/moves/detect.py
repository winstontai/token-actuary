"""Move detection by polling (webhooks are not in the hackathon plan).

Market-wide scan (tokens=None), about 4 requests per poll:
  - /coins/top_gainers_losers (duration 1h and 24h, top_coins=all): listed coins,
    mapped to a chain address through the cached /coins/list?include_platform=true
  - /onchain/networks/solana/trending_pools (duration 1h and 24h): long-tail pools
Token list: each token's top pool (cached a day) is read in batches of 30 through
/onchain/networks/{net}/pools/multi, whose price_change_percentage gives 1h/6h/24h
(GeckoTerminal computes it from the pool's own OHLCV). Coins with only a
coingecko_id go through /coins/markets (1h/24h).

De-duplication (`data/moves/seen.json`): one event per token per poll (the shortest
window past the threshold). Within COOLDOWN_H of a report in the same direction the
token is reported again only if its largest move grew by REPORT_GROWTH x and by at
least the threshold in points.

On-demand mode: a token list with threshold_pct <= 0 ("why did X move?") skips the
de-dup state and returns one event per available window, so the caller can pick.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Iterable

from ..contracts import MoveEvent, TokenRef
from ._common import MOVES_DIR, cget, disk_cached, gt_network, num, read_json, write_json

WINDOWS = ("1h", "6h", "24h")
COOLDOWN_H = 6.0
REPORT_GROWTH = 1.5
MIN_LIQUIDITY_USD = 10_000      # trending pools below this are ignored (noise)
STATE_PATH = MOVES_DIR / "seen.json"
TOP_POOL_PATH = MOVES_DIR / "top_pools.json"
TOP_POOL_TTL_H = 24.0

# Base assets that are never "the token that moved".
SKIP_ADDRESSES = {
    "So11111111111111111111111111111111111111112",   # wSOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
}


class _Cand:
    __slots__ = ("token", "price", "changes", "liquidity")

    def __init__(self, token: TokenRef, price: float, changes: dict[str, float], liquidity: float | None = None):
        self.token, self.price, self.changes, self.liquidity = token, price, changes, liquidity


def _key(t: TokenRef) -> str:
    return f"{t.network}:{t.address}"


# ---------------------------------------------------------------- market-wide

def _platform_map() -> dict[str, dict]:
    rows = disk_cached("coins_platforms.json", 86400,
                       lambda: cg_list_with_platforms())
    return {r["id"]: r for r in rows}


def cg_list_with_platforms() -> list[dict]:
    return cget("/coins/list", {"include_platform": "true"}, ttl=0)


def token_for_coin(coin_id: str, symbol: str | None, name: str | None) -> TokenRef:
    """Listed coin -> TokenRef on a chain GeckoTerminal knows (Solana preferred)."""
    platforms = {}
    try:
        platforms = (_platform_map().get(coin_id) or {}).get("platforms") or {}
    except Exception:
        pass
    platforms = {k: v for k, v in platforms.items() if k and v}
    order = (["solana"] if "solana" in platforms else []) + [p for p in platforms if p != "solana"]
    for plat in order:
        net = gt_network(plat)
        if net:
            return TokenRef(network=net, address=platforms[plat], symbol=(symbol or "").upper() or None,
                            name=name, coingecko_id=coin_id)
    # native coin (no contract): identified by its CoinGecko id only
    return TokenRef(network="coingecko", address=coin_id, symbol=(symbol or "").upper() or None,
                    name=name, coingecko_id=coin_id)


def _scan_gainers() -> list[_Cand]:
    out = []
    for duration in ("1h", "24h"):
        d = cget("/coins/top_gainers_losers", {"vs_currency": "usd", "duration": duration,
                                               "top_coins": "all", "price_change_percentage": "1h,24h"}, ttl=120)
        for row in (d.get("top_gainers") or []) + (d.get("top_losers") or []):
            price = num(row.get("usd"))
            if price is None:
                continue
            changes = {w: v for w in ("1h", "24h") if (v := num(row.get(f"usd_{w}_change"))) is not None}
            tok = token_for_coin(row["id"], row.get("symbol"), row.get("name"))
            out.append(_Cand(tok, price, changes, num(row.get("usd_24h_vol"))))
    return out


def _pool_cand(pool: dict, included: dict[str, dict], network: str) -> _Cand | None:
    a = pool.get("attributes") or {}
    base_id = (((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id", "")
    addr = base_id.split("_", 1)[1] if "_" in base_id else None
    if not addr or addr in SKIP_ADDRESSES:
        return None
    info = (included.get(base_id) or {}).get("attributes") or {}
    price = num(a.get("base_token_price_usd"))
    if price is None:
        return None
    pc = a.get("price_change_percentage") or {}
    changes = {w: v for w in WINDOWS if (v := num(pc.get("h" + w[:-1]))) is not None}
    tok = TokenRef(network=network, address=addr, symbol=info.get("symbol"), name=info.get("name"),
                   coingecko_id=info.get("coingecko_coin_id"))
    return _Cand(tok, price, changes, num(a.get("reserve_in_usd")))


def _scan_trending(network: str = "solana") -> list[_Cand]:
    out = []
    for duration in ("1h", "24h"):
        d = cget(f"/onchain/networks/{network}/trending_pools",
                 {"duration": duration, "include": "base_token", "page": 1}, ttl=120)
        included = {x["id"]: x for x in d.get("included") or []}
        for pool in d.get("data") or []:
            c = _pool_cand(pool, included, network)
            if c and (c.liquidity or 0) >= MIN_LIQUIDITY_USD:
                out.append(c)
    return out


# ---------------------------------------------------------------- token list

def top_pools(tokens: list[TokenRef]) -> dict[str, str | None]:
    """key -> most liquid pool where the token is base (None if GeckoTerminal has none).
    Uncached tokens are looked up 30 at a time via tokens/multi?include=top_pools; cached TOP_POOL_TTL_H."""
    cache = read_json(TOP_POOL_PATH, {})
    now = datetime.now(timezone.utc)
    out: dict[str, str | None] = {}
    todo: dict[str, list[TokenRef]] = {}
    for t in tokens:
        hit = cache.get(_key(t))
        if hit and now - datetime.fromisoformat(hit["at"]) < timedelta(hours=TOP_POOL_TTL_H):
            out[_key(t)] = hit["pool"]
        elif _key(t) not in out:
            out[_key(t)] = None
            todo.setdefault(t.network, []).append(t)
    for net, toks in todo.items():
        for i in range(0, len(toks), 30):
            chunk = toks[i:i + 30]
            try:
                d = cget(f"/onchain/networks/{net}/tokens/multi/{','.join(t.address for t in chunk)}",
                         {"include": "top_pools"}, ttl=600)
            except Exception as e:
                print(f"[moves] top pools lookup failed: {e}")
                continue
            best: dict[str, tuple[float, str]] = {}
            for p in d.get("included") or []:
                if p.get("type") != "pool":
                    continue
                base = (((p.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id", "")
                k = f"{net}:{base.split('_', 1)[-1]}"
                res = num((p.get("attributes") or {}).get("reserve_in_usd")) or 0.0
                if k in out and res > best.get(k, (-1.0, ""))[0]:
                    best[k] = (res, p["attributes"]["address"])
            for t in chunk:
                out[_key(t)] = best[_key(t)][1] if _key(t) in best else None
                cache[_key(t)] = {"pool": out[_key(t)], "at": now.isoformat()}
    write_json(TOP_POOL_PATH, cache)
    return out


def top_pool(token: TokenRef) -> str | None:
    return top_pools([token]).get(_key(token))


def _check_tokens(tokens: Iterable[TokenRef]) -> list[_Cand]:
    out: list[_Cand] = []
    by_net: dict[str, list[tuple[TokenRef, str]]] = {}
    cg_only: list[TokenRef] = []
    onchain = []
    for t in tokens:
        if t.network == "coingecko" or not t.address:
            if t.coingecko_id or t.address:
                cg_only.append(t)
        else:
            onchain.append(t)
    pools = top_pools(onchain) if onchain else {}
    for t in onchain:
        if pool := pools.get(_key(t)):
            by_net.setdefault(t.network, []).append((t, pool))
    for net, pairs in by_net.items():
        for i in range(0, len(pairs), 30):
            chunk = pairs[i:i + 30]
            d = cget(f"/onchain/networks/{net}/pools/multi/{','.join(p for _, p in chunk)}",
                     {"include": "base_token"}, ttl=60)
            pools = {x["attributes"]["address"]: x for x in d.get("data") or []}
            included = {x["id"]: x for x in d.get("included") or []}
            for t, p in chunk:
                if p in pools and (c := _pool_cand(pools[p], included, net)):
                    c.token = TokenRef(network=t.network, address=t.address, symbol=t.symbol or c.token.symbol,
                                       name=t.name or c.token.name,
                                       coingecko_id=t.coingecko_id or c.token.coingecko_id)
                    out.append(c)
    if cg_only:
        ids = [t.coingecko_id or t.address for t in cg_only]
        for i in range(0, len(ids), 250):
            rows = cget("/coins/markets", {"vs_currency": "usd", "ids": ",".join(ids[i:i + 250]),
                                           "price_change_percentage": "1h,24h"}, ttl=60)
            for r in rows:
                price = num(r.get("current_price"))
                if price is None:
                    continue
                changes = {w: v for w in ("1h", "24h")
                           if (v := num(r.get(f"price_change_percentage_{w}_in_currency"))) is not None}
                t = next(x for x in cg_only if (x.coingecko_id or x.address) == r["id"])
                out.append(_Cand(TokenRef(network=t.network, address=t.address, symbol=t.symbol or r["symbol"].upper(),
                                          name=t.name or r.get("name"), coingecko_id=r["id"]),
                                 price, changes, num(r.get("total_volume"))))
    return out


# ---------------------------------------------------------------- dedupe + emit

def _merge(cands: list[_Cand]) -> list[_Cand]:
    best: dict[str, _Cand] = {}
    for c in cands:
        k = _key(c.token)
        if k not in best or (c.liquidity or 0) > (best[k].liquidity or 0):
            if k in best:   # keep any windows the other source had
                c.changes = {**best[k].changes, **c.changes}
            best[k] = c
        else:
            best[k].changes = {**c.changes, **best[k].changes}
    return list(best.values())


def _is_new(rec: dict | None, sign: int, max_abs: float, threshold: float, now: datetime) -> bool:
    if not rec:
        return True
    age_h = (now - datetime.fromisoformat(rec["at"])).total_seconds() / 3600
    if age_h >= COOLDOWN_H or rec.get("sign") != sign:
        return True
    prev = float(rec.get("max_abs", 0))
    return max_abs >= prev * REPORT_GROWTH and max_abs >= prev + threshold


def emit(cands: list[_Cand], threshold_pct: float, dedupe: bool = True,
         now: datetime | None = None, all_windows: bool = False) -> list[MoveEvent]:
    now = now or datetime.now(timezone.utc)
    state = read_json(STATE_PATH, {}) if dedupe else {}
    events: list[MoveEvent] = []
    for c in _merge(cands):
        crossing = [w for w in WINDOWS if w in c.changes and abs(c.changes[w]) >= threshold_pct]
        if not crossing:
            continue
        if all_windows:
            events += [MoveEvent(token=c.token, pct_change=round(c.changes[x], 2), window=x, price_usd=c.price,
                                 detected_at=now) for x in crossing]
            continue
        w = crossing[0]
        pct = c.changes[w]
        sign = 1 if pct > 0 else -1
        max_abs = max(abs(c.changes[x]) for x in crossing if (c.changes[x] > 0) == (sign > 0))
        k = _key(c.token)
        if dedupe and not _is_new(state.get(k), sign, max_abs, threshold_pct, now):
            continue
        events.append(MoveEvent(token=c.token, pct_change=round(pct, 2), window=w, price_usd=c.price,
                                detected_at=now))
        state[k] = {"at": now.isoformat(), "sign": sign, "max_abs": max_abs, "window": w, "pct": pct}
    if dedupe:
        cutoff = now - timedelta(hours=48)
        state = {k: v for k, v in state.items() if datetime.fromisoformat(v["at"]) >= cutoff}
        write_json(STATE_PATH, state)
    order = {w: i for i, w in enumerate(WINDOWS)}
    events.sort(key=lambda e: (order[e.window], -abs(e.pct_change)))
    return events


def detect(tokens: list[TokenRef] | None, threshold_pct: float, dedupe: bool = True) -> list[MoveEvent]:
    if tokens is None:
        cands: list[_Cand] = []
        for scan in (_scan_gainers, _scan_trending):
            try:
                cands += scan()
            except Exception as e:  # one source down must not kill the poll
                print(f"[moves] {scan.__name__} failed: {e}")
        return emit(cands, threshold_pct, dedupe=dedupe)
    cands = _check_tokens(tokens)
    if threshold_pct <= 0:     # on-demand question, not a poll
        return emit(cands, threshold_pct, dedupe=False, all_windows=True)
    return emit(cands, threshold_pct, dedupe=dedupe)
