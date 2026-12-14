"""Is a token trending, or about to? Two questions: is it on CoinGecko's trending lists, and is it being traded
much more in the last hour than in its usual hour today."""
from __future__ import annotations

from ..contracts import Source, TokenRef, Trend
from .. import cg
from . import api, facts
from .fmt import num, parse_ts, usd

SURGE = 3.0                  # last hour vs the usual hour
MIN_HOUR_USD, MIN_TRADERS = 1_000, 20      # a few people trading with themselves is not a trend
MIN_AGE_H = 6                # younger tokens have no usual hour yet
NAMES = {"solana": "Solana", "eth": "Ethereum", "bsc": "BNB Chain", "base": "Base", "arbitrum": "Arbitrum",
         "polygon_pos": "Polygon", "avax": "Avalanche", "ton": "TON", "sui-network": "Sui"}


def searched_rank(coin_id: str | None) -> int | None:
    """Place among the coins people search most on CoinGecko (top 15). Raises LookupError without data."""
    got = api.safe_get("/search/trending")
    if got is None:
        raise LookupError
    ids = [(c.get("item") or {}).get("id") for c in got.get("coins") or []]
    return ids.index(coin_id) + 1 if coin_id in ids else None


def traded_rank(token: TokenRef, window: str) -> int | None:
    """Place on GeckoTerminal's trending list of its network. Raises LookupError without data."""
    got = api.safe_get(f"/onchain/networks/{token.network}/trending_pools", {"duration": window, "page": 1})
    if got is None:
        raise LookupError
    order = dict.fromkeys(((((p.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id") or "").lower()
                          for p in got.get("data") or [])
    me = f"{token.network}_{token.address}".lower()
    return list(order).index(me) + 1 if me in order else None


def pace(pools: list[dict]) -> tuple[float, float | None, int]:
    """(USD traded in the last hour, in the usual hour before it today, traders in the last hour)."""
    of = lambda p, k, w: num(((p.get("attributes") or {}).get(k) or {}).get(w)) or 0  # noqa: E731
    hour, day = sum(of(p, "volume_usd", "h1") for p in pools), sum(of(p, "volume_usd", "h24") for p in pools)
    traders = max((int(num((((p.get("attributes") or {}).get("transactions") or {}).get("h1") or {}).get("unique_traders")) or 0)
                   for p in pools), default=0)
    born = [t for p in pools if (t := parse_ts((p.get("attributes") or {}).get("pool_created_at")))]
    hours = min(24.0, (facts.now_utc() - min(born)).total_seconds() / 3600) if born else 24.0
    return hour, (max(0.0, day - hour) / (hours - 1) if hours >= MIN_AGE_H else None), traders


def look(token: TokenRef) -> Trend | None:
    """None when CoinGecko did not answer: not knowing is not the same as "not trending"."""
    pools = api.token_pools(token.network, token.address)
    try:
        searched = searched_rank(token.coingecko_id)
        now, today = (traded_rank(token, "1h"), traded_rank(token, "24h")) if pools else (None, None)
    except LookupError:
        return None
    hour, usual, traders = pace(pools)
    times = hour / usual if usual else None
    where = NAMES.get(token.network, token.network.replace("_", " ").replace("-", " ").title())
    spots = [f"#{now} on {where} this hour" if now else f"#{today} on {where} today" if today else "",
             f"#{searched} most searched on CoinGecko" if searched else ""]
    spots = [s for s in spots if s]
    busy = bool(times and times >= SURGE and hour >= MIN_HOUR_USD and traders >= MIN_TRADERS)
    if spots:
        extra = f"trading {times:.0f}x its usual hour" if busy else \
            "cooling off" if times is not None and times < 0.4 and usual >= MIN_HOUR_USD else ""
        status, text = "trending", "Trending: " + " \u00b7 ".join(spots + ([extra] if extra else []))
    elif busy:
        status, text = "heating_up", f"Getting trendy: {times:.0f}x its usual trading in the last hour"
    else:
        status, text = "no", "Not trending right now"
    detail = ""
    if pools:
        detail = f"Traded in the last hour: {usd(hour)}" + (f" (usual hour today: {usd(usual)})" if usual is not None else "")
        detail += ". Trending means attention, not safety."
    page = Source("GeckoTerminal", cg.token_page(token.network, token.address)) if pools else \
        Source("CoinGecko", cg.coin_page(token.coingecko_id or ""))
    return Trend(status, text, detail, [page])
